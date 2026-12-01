"""Deterministic anonymizer for captured portal pages and API responses, to turn them into test fixtures.

Every sensitive value is swapped for a fake of the same kind (a CNJ number keeps its J.TR.OOOO segments and valid
check digits, a CPF or CNPJ gets invalid check digits, a hash stays hex of the same length), and every byte outside
the swapped values is kept, malformed HTML included. The same value maps to the same fake everywhere, so ids that
link a list to a detail page still line up. The mapping is keyed by a salt that must stay out of the repository:
with a public salt, small spaces such as a CNJ sequence or a CPF could be brute-forced back.

    ANON_SALT=... python -m tools.anonymize --names names.txt --vocabulary raw_dir/ raw.html fixture.html
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import html
import os
import re
import sys
import unicodedata
from collections.abc import Iterable
from pathlib import Path


def _words(text: str) -> list[str]:
    return text.split()


UFS = _words("AC AL AM AP BA CE DF ES GO MA MG MS MT PA PB PE PI PR RJ RN RO RR RS SC SE SP TO")
UF = "(?:" + "|".join(UFS) + ")"

# Words that name institutions, courts, procedure or the page itself; never treated as part of a person's name.
STOPWORDS = frozenset(
    _words(
        """
        a ao aos as da das de del di do dos du e em la le na nas no nos o os para por pela pelo y van von s sa ltda
        me epp eireli cia companhia sociedade associacao fundacao instituto nacional federal estadual municipal
        municipio estado uniao republica brasil brasileiro brasileira banco caixa economica seguro seguros
        seguradora previdencia social ministerio publico defensoria procuradoria advocacia geral fazenda receita
        tribunal justica juizo juizado vara turma camara secao comarca foro forum regional regiao superior especial
        civel criminal federal trabalho eleitoral militar fazenda publica familia sucessoes infancia juventude
        execucao fiscal fiscais recursal recursais gabinete desembargador desembargadora juiz juiza relator
        relatora ministro ministra advogado advogada procurador procuradora autor autora reu re requerente
        requerido requerida exequente executado executada impetrante impetrado apelante apelado agravante agravado
        parte partes polo ativo passivo terceiro interessado interessada perito perita testemunha representante
        processo processos acao acoes classe assunto assuntos peticao inicial evento eventos documento documentos
        intimacao intimacoes citacao citacoes audiencia audiencias prazo prazos aberto fechado pendente pendentes
        custas deposito depositos guia guias mensagem mensagens painel relacao consulta pesquisa lista detalhe capa
        arvore sentenca despacho decisao acordao certidao mandado oficio juntada distribuicao distribuido sorteio
        conclusao conclusos remessa recebimento baixa definitiva arquivado arquivamento ciencia leitura data hora
        dia mes ano sim nao total pagina proxima anterior todos todas nenhum situacao status tipo numero codigo
        valor sistema eletronico judicial judiciario procedimento comum ordinario sumario cumprimento reclamacao
        trabalhista mandado seguranca alimentos divorcio inventario usucapiao indenizacao danos morais materiais
        cobranca consumidor contrato bancario servidor servidores fazendaria orgao julgador secretaria unidade
        cartorio central jus eproc projudi pje esaj jpe stj stf tst trf trt tj tjsc tjrj tjrs tjpr
        sala inicio termino local arquivados arquivadas ativos ativas baixados baixadas outros outras area
        advogados primeira segunda terceira grau instancia principal recurso recursos dados movimentacao
        movimentacoes julgamento pauta expediente expedientes acervo meus minhas novo nova cnj oab cpf cnpj
        xhtml html dtd org www http https diario peticionamento protocolo marcar conciliacao pessoa
        """
    )
)

# Keys that always hold a person's or company's name; a bare "nome"/"name" only counts beside person evidence.
PERSON_KEYS = re.compile(
    r"(?i)^(?:nome_?(?:parte|advogad[oa]|completo|social|pessoa|autor|reu|destinatario|remetente|interessad[oa]|"
    r"representante|usuario|magistrad[oa]|relator|juiz|procurador|servidor)\w*|razao_?social|advogad[oa]s?|autor|reu|"
    r"destinatario|remetente|interessad[oa]|representante|procurador|relator|magistrad[oa]|juiz[a]?|signatario|"
    r"assinante|pessoa|polo_?(?:ativo|passivo)\w*|(?:party|part|lawyer|person|full)_?name|fullname)$"
)
FREE_TEXT_KEYS = re.compile(r"(?i)^(?:descricao|teor|texto|conteudo|despacho|decisao|inteiro_?teor)$")
BARE_NAME_KEYS = re.compile(r"(?i)^(?:nome|name|nome_?completo)$")
PERSON_EVIDENCE = re.compile(
    r"(?i)cpf|cnpj|tax_?id|documento|oab|polo|pole|role|tipo_?parte|advogad|lawyer|represent|login|e-?mail|sexo|nasc"
)
SECRET_KEYS = re.compile(
    r"(?i)(cpf|cnpj|tax_?id|documento|doc_?num|num_?doc|\brg\b|^rg$|telefone|phone|celular|fone|e-?mail|"
    r"endereco|endereço|logradouro|bairro|complemento|\bcep\b|^cep$|token|hash|^key$|_key$|chave|senha|password|"
    r"secret|session|sessao|^sid$|jsessionid|viewstate|csrf|xsrf|nonce|cookie|authorization|^auth|signature|"
    r"assinatura|ticket|guia|boleto|cd_?processo|numero_?registro|ordem_?dj|numero_?ordem|pwd|passcode|rpid|^seq$|seq_?parte|^processo$|n(?:umero|um|u)_?processo|processo_?n(?:umero|um)|numero_?unico|seq_?indice_?processo|valor_?(?:da_?)?(?:causa|acao)|^registro$|processo_?classe|nu_?seq|seq_?pub|cd_?local|codigo_?barras|linha_?digitavel|^oab$|oab_?num|num\w*_?oab|inscricao)"
)

SYLLABLES = _words(
    "ba be bi bo bu ca ce co cu da de di do du fa fe fi fo ga ge go la le li lo lu ma me mi mo mu na ne ni no nu "
    "pa pe pi po ra re ri ro ru sa se si so ta te ti to tu va ve vi vo za ze zi lan ber mar ton ral vel dor nel quin"
)


def person_key(key: str) -> bool:
    """Keys are short; a long one is data, and the key patterns would backtrack on it."""
    return len(key) <= 80 and bool(PERSON_KEYS.match(key))


def secret_key(key: str) -> bool:
    return len(key) <= 200 and bool(SECRET_KEYS.search(key))


LETTER = r"[^\W\d_]"
WORD = r"[^\W\d_]+(?:'[^\W\d_]+)?"
DATE_VALUE = re.compile(
    r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:Z|[+-]\d{2}:?\d{2})?|\d{2}/\d{2}/\d{4}(?: \d{2}:\d{2}(?::\d{2})?)?"
)
# Labels after which the next capitalised words are a person's name, whatever those words are (Dr(a). Pedra Nuvem).
PERSON_POSITION = re.compile(
    r"(?:Dr\(a\)\.|\bDra?\.|\bDoutora?\b|\bDesembargadora?\b|\bMinistr[oa]\b|"
    r"\b(?:Respons[áa]vel|Magistrad[oa]|Ju[íi]za?|Relatora?|Advogad[oa]s?|Procuradora?|Polo\s+(?:[Aa]tivo|[Pp]assivo)|"
    r"Servidora?|Destinat[áa]rio|Remetente|Requerente|Requerid[oa]|Autora?|R[ée]u|Exequente|Executad[oa]|Impetrante|"
    r"Apelante|Apelad[oa]|Agravante|Agravad[oa]|Recorrente|Recorrid[oa]|Interessad[oa])\s*(?::|(?=\s*<)))"
    r"(?:\s|&nbsp;|<[^<>]{0,200}>)*"
)
NAME_WORD = r"[A-ZÀ-Ý](?:[A-Za-zÀ-ÿ'´]|&[A-Za-z]{2,8};)+"
NAME_RUN = re.compile(rf"{NAME_WORD}(?:[ ](?:(?:de|da|do|das|dos|e|DE|DA|DO|DAS|DOS|E)[ ])?{NAME_WORD})*")

# One letter, raw or written as an HTML entity, a JSON escape or a URL escape of a Latin-1 letter.
LETTER_UNIT = (
    r"(?:[^\W\d_]|&[A-Za-z](?:acute|grave|circ|tilde|uml|cedil);|&#(?:19[2-9]|2[0-4]\d|25[0-5]);|&#x[c-fC-F][0-9a-fA-F];"
    r"|\\u00[c-fC-F][0-9a-fA-F]|%C3%[89ABab][0-9A-Fa-f]|%c3%[89ABab][0-9A-Fa-f]|%[c-fC-F][0-9A-Fa-f])"
)
# Escapes are matched on their own first, so the n of a JSON newline never glues onto the name after it.
SCAN = re.compile(rf"\\[nrtbf\"/\\]|(?:{LETTER_UNIT})+|\\u[0-9a-fA-F]{{4}}")
# What may sit between the words of one name: spaces, the dots of initials, a URL-encoded space.
GAP = re.compile(r"(?:\s|&nbsp;|&#160;|\\u00a0|\.|\+|%20)+")


def fold(value: str) -> str:
    """Upper case without accents: the key a name token is mapped by."""
    return "".join(c for c in unicodedata.normalize("NFKD", value) if not unicodedata.combining(c)).upper()


def cpf_valid(digits: str) -> bool:
    if len(digits) != 11 or len(set(digits)) == 1:
        return False
    for size in (9, 10):
        total = sum(int(d) * (size + 1 - i) for i, d in enumerate(digits[:size]))
        if (total * 10 % 11) % 10 != int(digits[size]):
            return False
    return True


def cnpj_valid(digits: str) -> bool:
    if len(digits) != 14 or len(set(digits)) == 1:
        return False
    for size in (12, 13):
        weights = [6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2][13 - size :]
        total = sum(int(d) * w for d, w in zip(digits[:size], weights, strict=True))
        check = 0 if total % 11 < 2 else 11 - total % 11
        if check != int(digits[size]):
            return False
    return True


def cnj_check(sequence: str, year: str, segment: str, court: str, origin: str) -> str:
    return f"{98 - int(sequence + year + segment + court + origin + '00') % 97:02d}"


def cnj_valid(digits: str) -> bool:
    return len(digits) == 20 and digits[7:9] == cnj_check(
        digits[:7], digits[9:13], digits[13], digits[14:16], digits[16:]
    )


def _plausible_time(digits: str) -> bool:
    """Epoch seconds or milliseconds, or a compact date/time: kept, the parsers turn them into dates."""
    number = int(digits)
    if len(digits) == 10 and 946_684_800 <= number <= 2_145_916_800:
        return True
    if len(digits) == 13 and 946_684_800_000 <= number <= 2_145_916_800_000:
        return True
    if len(digits) not in (8, 12, 14):
        return False
    clock = digits[8:]
    if clock and not (int(clock[:2]) <= 23 and int(clock[2:4]) <= 59 and int(clock[4:6] or 0) <= 59):
        return False
    for year, month, day in ((digits[:4], digits[4:6], digits[6:8]), (digits[4:8], digits[2:4], digits[:2])):
        if 1900 <= int(year) <= 2100 and 1 <= int(month) <= 12 and 1 <= int(day) <= 31:
            return True
    return False


def _decode_escapes(text: str) -> str:
    text = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)
    text = re.sub(r"&#x([0-9a-fA-F]+);", lambda m: chr(int(m.group(1), 16)), text)
    text = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), text)
    text = re.sub(
        r"&([A-Za-z])(acute|grave|circ|tilde|uml|cedil);",
        lambda m: unicodedata.normalize(
            "NFC",
            m.group(1) + {"acute": "́", "grave": "̀", "circ": "̂", "tilde": "̃", "uml": "̈", "cedil": "̧"}[m.group(2)],
        ),
        text,
    )

    def percent(match: re.Match[str]) -> str:
        raw = bytes(int(h, 16) for h in re.findall(r"%([0-9a-fA-F]{2})", match.group(0)))
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1")

    return re.sub(r"(?:%[0-9a-fA-F]{2})+", percent, text)


# Values found by their shape, wherever they sit; the order is the priority at one position.
STRUCTURED_RULES = [
    ("email", r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+"),
    (
        "uuid",
        r"(?<![0-9A-Za-z])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![0-9A-Za-z])",
    ),
    ("cnj", r"(?<!\d)\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}(?!\d)"),
    ("cnpj", r"(?<!\d)\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}(?!\d)"),
    (
        "cpf",
        r"(?<![\d*])[\d*xX]{3}[. ]?[\d*xX]{3}[. ]?[\d*xX]{3}[- ][\d*xX]{2}(?![\d*])|(?<![\d*])[\d*xX]{3}\.[\d*xX]{3}\.[\d*xX]{3}-?[\d*xX]{2}(?![\d*])",
    ),
    (
        "phone",
        (
            r"\(\d{2}\)\s?\d{4,5}[-\s.]?\d{4}(?!\d)|(?<![\d.-])9\d{4}-\d{4}(?![\d-])|(?<![\d.-])\d{2}\s\d{4,5}\s\d{4}(?![\d-])"
            r"|(?i:\bfones?|\btelefones?|\btel\.)[^\w<\n]{0,4}\d[\d()\s.,-]{6,60}\d"
        ),
    ),
    ("cep", r"(?<![\d.-])\d{5}-\d{3}(?![\d-])|(?i:cep)\W{0,3}\d{2}\.?\d{3}-?\d{3}"),
    (
        "hex",
        r"(?<![0-9A-Za-z])(?=[0-9a-fA-F]{0,512}[a-fA-F])(?=[0-9a-fA-F]{0,512}\d)[0-9a-fA-F]{16,}(?![0-9A-Za-z])",
    ),
    ("jwt", r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"),
    (
        "token",
        (
            r"(?<![A-Za-z0-9+/])(?=(?:[A-Za-z+/=]{0,256}\d){3})(?=(?:[a-z0-9+/=]{0,256}[A-Z]){3})(?=(?:[A-Z0-9+/=]{0,256}[a-z]){3})"
            r"(?![A-Za-z0-9+/]{0,256}[a-z]{6})[A-Za-z0-9+/]{20,}={0,2}(?![A-Za-z0-9+/])"
        ),
    ),
    ("tjmg", r"(?<![\d.])\d\.\d{4}\.\d{2}\.\d{6}-\d(?:/\d{3})?(?!\d)"),
    (
        "oab",
        rf"(?i:OAB)[\s/:º°nN.-]{{0,6}}(?:{UF}[\s/:-]{{0,3}})?\d[\d.]{{2,8}}[A-Z]?|(?<![A-Za-z]){UF}0*\d{{4,7}}[A-Z]?(?!\d)|(?<![\d.])\d[\d.]{{2,8}}(?:-\d)?\s?[/-]\s?{UF}(?![A-Za-z])|(?<![\d.A-Za-z])\d{{4,7}}{UF}(?![A-Za-z])",
    ),
    ("birth", r"(?i:nascimento|nasc\.)\W{0,20}\d{2}/\d{2}/\d{4}"),
    (
        "document",
        r"(?i:guia|boleto|protocolo|matr[íi]cula|\bRG\b|documento n|doc\. n)[^\d<\n]{0,15}(?!\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4})\d[\d.\-/]{3,}",
    ),
    ("code", r"(?<![0-9A-Z])(?=[0-9A-Z]{0,20}[A-Z])(?=(?:[A-Z]{0,20}\d){4})[0-9A-Z]{10,20}(?![0-9A-Z])"),
    ("registro", r"(?<![\d/])\d{4}/\d{7}-\d(?![\d-])"),
    ("numyear", r"(?<![\d/.])\d{4,8}/(?:(?:19|20)\d{2}|\d{2})(?![\d/])"),
    ("meeting", r"(?<!\d)(?<!\d\s)\d{3}[ -]\d{3,4}[ -]\d{4}(?![\d])"),
    (
        "password",
        r"(?i:senha|password|passcode|c[óo]digo de acesso)\s*[:=]\s*[^\s\"'<>,&;\\]{3,40}",
    ),
    ("meetlink", r"(?:meet\.google\.com|meet\.jit\.si|whereby\.com|webex\.com/meet)/[A-Za-z0-9._-]+"),
    (
        "classnum",
        (
            r"(?<![\w])(?!(?:GET|POST|PUT|HEAD|HTTP)\s)(?:(?=[a-z]*[A-Z][a-z]*[A-Z])[A-Za-z]{2,10}\s+(?:n[º°.]\s*)?(?:\d{1,3}(?:\.\d{3}){1,2}|\d{3,8})"
            r"|[A-Z][a-z]{1,3}\.?\s+(?:n[º°.]\s*)?(?!(?:19|20)\d{2}(?![\d.]))(?:\d{1,3}(?:\.\d{3}){1,2}|\d{3,8}))"
            r"(?![\d\w]|[.,]\d)"
        ),
    ),
    ("money", r"R\$\s?(?:&nbsp;)?\d{1,3}(?:\.\d{3})*,\d{2}(?!\d)|(?<![\d.,])\d{1,3}(?:\.\d{3})+,\d{2}(?![\d,])"),
    ("digits", r"(?<!\d)\d{7,}(?!\d)"),
]
STRUCTURED = re.compile("|".join(f"(?P<{name}>{body})" for name, body in STRUCTURED_RULES))


class Anonymizer:
    def __init__(self, salt: str | bytes, names: Iterable[str] = (), vocabulary: Iterable[str] = ()):
        if not salt:
            raise ValueError("a salt is required: without one the fakes could be brute-forced back to the originals")
        self.salt = salt.encode("utf-8") if isinstance(salt, str) else salt
        self.vocabulary = set(STOPWORDS) | {fold(w).lower() for w in vocabulary}
        self.known_tokens: set[str] = set()
        self.phrases: dict = {}
        for name in names:
            self.add_name(name)

    # -- fakes -------------------------------------------------------------------------------------------------

    def _stream(self, kind: str, value: str):
        counter = 0
        while True:
            block = hmac.new(self.salt, f"{kind}\0{value}\0{counter}".encode(), hashlib.sha256).digest()
            yield from block
            counter += 1

    def scramble(self, value: str, kind: str = "value") -> str:
        """Same length, same character classes, punctuation kept; hex stays hex."""
        hexadecimal = bool(re.fullmatch(r"[0-9a-f]+", value)) or bool(re.fullmatch(r"[0-9A-F]+", value))
        stream = self._stream(kind, value)
        out = []
        for char in value:
            byte = next(stream)
            if char.isdigit() and char.isascii():
                out.append(str(byte % 10))
            elif hexadecimal and char.isalpha():
                letter = "abcdef"[byte % 6]
                out.append(letter.upper() if char.isupper() else letter)
            elif "a" <= char <= "z":
                out.append(chr(97 + byte % 26))
            elif "A" <= char <= "Z":
                out.append(chr(65 + byte % 26))
            elif char.isalpha():
                out.append(chr((97 if char.islower() else 65) + byte % 26))
            else:
                out.append(char)
        result = "".join(out)
        if result == value and any(c.isalnum() for c in value):
            return self.scramble(value, kind + "'")
        return self._invalidate_tax_ids(result)

    @staticmethod
    def _invalidate_tax_ids(value: str) -> str:
        """A fake must never be a valid CPF or CNPJ, so the leak test can treat every valid one as real."""
        digits = re.sub(r"\D", "", value)
        if (len(digits) == 11 and cpf_valid(digits)) or (len(digits) == 14 and cnpj_valid(digits)):
            last = max(i for i, c in enumerate(value) if c.isdigit())
            return value[:last] + str((int(value[last]) + 1) % 10) + value[last + 1 :]
        return value

    def digits(self, value: str, *, keep_times: bool = True) -> str:
        if len(value) == 20 and cnj_valid(value):
            return self.cnj(value[:7], value[9:13], value[13], value[14:16], value[16:], formatted=False)
        if keep_times and _plausible_time(value) and not (len(value) == 14 and cnpj_valid(value)):
            return value
        fake = list(self.scramble(value, "digits"))
        if value[0] != "0" and fake[0] == "0":
            fake[0] = str(int(value[0]) or 1)
        return self._invalidate_tax_ids("".join(fake))

    def cnj(self, sequence: str, year: str, segment: str, court: str, origin: str, *, formatted: bool) -> str:
        stream = self._stream("cnj", sequence + year + segment + court + origin)
        fake = "".join(str(next(stream) % 10) for _ in range(7))
        if fake == sequence:
            fake = fake[:-1] + str((int(fake[-1]) + 1) % 10)
        check = cnj_check(fake, year, segment, court, origin)
        if formatted:
            return f"{fake}-{check}.{year}.{segment}.{court}.{origin}"
        return f"{fake}{check}{year}{segment}{court}{origin}"

    def fake_name(self, token: str) -> str:
        key = fold(token)
        stream = self._stream("name", key)
        if len(key) == 1:
            letter = chr(65 + (ord(key) - 65 + 1 + next(stream) % 25) % 26) if key.isalpha() else key
            return letter if token.isupper() else letter.lower()
        size = 2 + next(stream) % 2
        fake = "".join(SYLLABLES[next(stream) % len(SYLLABLES)] for _ in range(size))
        if fold(fake) == key:
            fake += "n"
        if token.isupper():
            return fake.upper()
        if token[:1].isupper():
            return fake.capitalize()
        return fake

    # -- names -------------------------------------------------------------------------------------------------

    @staticmethod
    def _trie_add(trie: dict, name: str) -> list[str]:
        tokens = [fold(token) for token in re.findall(WORD, _decode_escapes(name))]
        tokens = [token for token in tokens if token.isascii() and token.isalpha()]
        if len(tokens) >= 2 and any(len(token) == 1 or token.lower() not in STOPWORDS for token in tokens):
            node = trie
            for token in tokens:
                node = node.setdefault(token, {})
            node[""] = {}
        return tokens

    def add_name(self, name: str) -> None:
        for token in self._trie_add(self.phrases, name):
            if len(token) >= 2 and token.lower() not in STOPWORDS:
                self.known_tokens.add(token)

    @staticmethod
    def _names_under_person_keys(text: str) -> list[str]:
        pairs = re.finditer(r'"([A-Za-z_][\w-]*)"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
        return [_decode_escapes(m.group(2)) for m in pairs if person_key(m.group(1))]

    def _name_tokens_from_runs(self, text: str, vocabulary: set[str]) -> set[str]:
        """Runs of two or more capitalised words whose words are not ordinary vocabulary read as names."""
        plain = _decode_escapes(text)
        capital = r"(?:[A-ZÀ-Ý][A-ZÀ-Ý']+|[A-ZÀ-Ý][a-zà-ÿ']+)"
        connector = r"(?:\s(?:de|da|do|das|dos|e|DE|DA|DO|DAS|DOS|E|De|Da|Do|Dos|Das))?"
        found = set()
        for run in re.finditer(rf"(?<!{LETTER}){capital}(?:{connector}\s{capital})+(?!{LETTER})", plain):
            for token in re.findall(WORD, run.group(0)):
                folded = fold(token)
                if len(folded) >= 3 and folded.lower() not in vocabulary and folded.isascii():
                    found.add(folded)
        return found

    def _fake_like(self, decoded: str) -> str:
        if decoded.isupper() or len(decoded) == 1:
            return self.fake_name(decoded)
        if decoded[:1].isupper():
            return self.fake_name(decoded[:1] + decoded[1:].lower())
        return self.fake_name(decoded.lower())

    def _person_positions(self, text: str) -> tuple[str, set[str]]:
        """Swap the name right after a person label, ordinary words included, and return its words."""
        found: set[str] = set()
        out, last = [], 0
        for label in PERSON_POSITION.finditer(text):
            if label.end() < last:
                continue
            run = NAME_RUN.match(text, label.end())
            if not run:
                continue
            for word in re.finditer(NAME_WORD, run.group(0)):
                decoded = html.unescape(_decode_escapes(word.group(0)))
                if fold(decoded).lower() in STOPWORDS:
                    continue
                found.add(fold(decoded))
                out.append(text[last : run.start() + word.start()])
                out.append(self._fake_like(decoded))
                last = run.start() + word.end()
        out.append(text[last:])
        return "".join(out), found

    def _replace_phrases(self, text: str, trie: dict) -> str:
        """Whole known names, in any case and even when every word is ordinary vocabulary (Pedra de Vento Filho)."""
        words = [(m.start(), m.end(), _decode_escapes(m.group(0))) for m in SCAN.finditer(text)]
        words = [w for w in words if w[2][:1].isalpha()]
        out, last, i = [], 0, 0
        while i < len(words):
            node, j, end = trie, i, None
            while j < len(words):
                if j > i and not GAP.fullmatch(text[words[j - 1][1] : words[j][0]]):
                    break
                node = node.get(fold(words[j][2]))
                if node is None:
                    break
                j += 1
                if "" in node:
                    end = j
            if end is None:
                i += 1
                continue
            for start, stop, decoded in words[i:end]:
                if len(decoded) > 1 and fold(decoded).lower() in STOPWORDS:
                    continue
                out.append(text[last:start])
                out.append(self._fake_like(decoded))
                last = stop
            i = end
        out.append(text[last:])
        return "".join(out)

    def _replace_names(self, text: str, tokens: set[str]) -> str:
        if not tokens:
            return text

        def swap(match: re.Match[str]) -> str:
            word = match.group(0)
            decoded = _decode_escapes(word)
            if fold(decoded) not in tokens or not decoded[:1].isupper():
                return word
            return self._fake_like(decoded)

        return SCAN.sub(swap, text)

    # -- structured values -------------------------------------------------------------------------------------

    def _keyed_value(self, value: str) -> str:
        """A value whose shape the structured pass knows is left to it, so it gets the same fake everywhere."""
        if value.isdigit() and len(value) < 20:
            return self.digits(value, keep_times=False)
        if STRUCTURED.fullmatch(value) or DATE_VALUE.fullmatch(value):
            return value
        return self.scramble(value, "keyed")

    def _keyed(self, text: str) -> str:
        def json_value(match: re.Match[str]) -> str:
            key, value = match.group(2), match.group(3)
            if FREE_TEXT_KEYS.match(key) and len(value) > 150:
                parts = re.split(r"(\\u[0-9a-fA-F]{4}|\\.)", value)
                return (
                    match.group(1)
                    + "".join(p if p.startswith("\\") else self.scramble(p, "text") for p in parts)
                    + match.group(4)
                )
            if not secret_key(key) or not value:
                return match.group(0)
            return match.group(1) + self._keyed_value(value) + match.group(4)

        text = re.sub(r'("([A-Za-z_][\w-]*)"\s*:\s*")((?:[^"\\]|\\.)*)(")', json_value, text)

        def json_number(match: re.Match[str]) -> str:
            if not secret_key(match.group(2)):
                return match.group(0)
            return match.group(1) + self._keyed_value(match.group(3))

        text = re.sub(r'("([A-Za-z_][\w-]*)"\s*:\s*)(\d+)(?=\s*[,}\]])', json_number, text)

        def param(match: re.Match[str]) -> str:
            if not secret_key(match.group(2)):
                return match.group(0)
            return match.group(1) + self._keyed_value(match.group(3))

        text = re.sub(r"((?<![\w.-])([A-Za-z_][\w.-]*)=)([^&\"'#\s<>;,\\|]+)", param, text)

        def input_tag(match: re.Match[str]) -> str:
            tag = match.group(0)
            names = " ".join(re.findall(r"""\b(?:name|id)\s*=\s*["']?([^"'\s>]+)""", tag))
            if not secret_key(names):
                return tag
            return re.sub(
                r"""(\bvalue\s*=\s*)(["'])(.*?)\2""",
                lambda v: v.group(1) + v.group(2) + self._keyed_value(v.group(3)) + v.group(2),
                tag,
                flags=re.S,
            )

        text = re.sub(r"<input\b[^>]*>", input_tag, text, flags=re.I)

        def user_attribute(match: re.Match[str]) -> str:
            return match.group(1) + self._keyed_value(match.group(2))

        text = re.sub(
            r"""(\bdata-[\w-]*(?:usuario|user|pessoa|conta|login|advogado|cpf|oab)[\w-]*\s*=\s*["'])(?![^"']*\s)([^"']+)""",
            user_attribute,
            text,
            flags=re.I,
        )

        def header(match: re.Match[str]) -> str:
            return match.group(1) + self._keyed_value(match.group(2))

        return re.sub(
            r"(?im)^((?:set-cookie|cookie|authorization|proxy-authorization|x-[\w-]*(?:token|session|csrf|auth)[\w-]*)"
            r"\s*:\s*)(.+?)(?=\r?$)",
            header,
            text,
        )

    def _structured(self, text: str) -> str:

        def swap(match: re.Match[str]) -> str:
            kind, value = match.lastgroup or "", match.group(0)
            if kind == "email":
                local = self.scramble(value.split("@", 1)[0], "email").lower()
                return f"{local}@exemplo.com.br"
            if kind == "cnj":
                year, segment, court, origin = value[11:].split(".")
                return self.cnj(value[:7], year, segment, court, origin, formatted=True)
            if kind == "digits":
                return self.digits(value)
            if kind == "registro":
                fake = self.digits(re.sub(r"\D", "", value), keep_times=False)
                return f"{fake[:4]}/{fake[4:11]}-{fake[11]}"
            if kind == "numyear":
                number, year = value.split("/")
                return f"{self.digits(number, keep_times=False)}/{year}"
            if kind in ("meeting", "password", "meetlink"):
                parts = re.match(r"(.*?[:=/]\s*)?(.*)", value, flags=re.S)
                return (parts.group(1) or "") + self.scramble(parts.group(2), kind)
            if kind in ("classnum", "money"):
                number = re.search(r"\d[\d.,]*$", value)
                fake = iter(self.digits(re.sub(r"\D", "", number.group(0)), keep_times=False))
                return value[: number.start()] + re.sub(r"\d", lambda _: next(fake), number.group(0))
            if kind == "tjmg":
                return value[:10] + re.sub(r"\d+", lambda d: self.scramble(d.group(0), kind), value[10:])
            if kind in ("oab", "birth", "document", "cep", "phone"):
                return re.sub(r"\d+", lambda d: self.scramble(d.group(0), kind), value)
            return self.scramble(value, kind)

        return STRUCTURED.sub(swap, text)

    def _addresses(self, text: str) -> str:
        def swap(match: re.Match[str]) -> str:
            return f"{match.group(1)} {self.fake_name(match.group(2).strip().title())}"

        return re.sub(
            r"(?<!\w)((?i:rua|avenida|av\.|travessa|alameda|rodovia|estrada|pra[çc]a|servid[ãa]o|loteamento))\s+"
            r"([^<>\"\n\\|;,\d]{3,60}?)(?=[,<\"\n\\|;\d-]|$)",
            swap,
            text,
        )

    # -- entry points ------------------------------------------------------------------------------------------

    def anonymize_text(self, text: str, vocabulary: Iterable[str] = ()) -> str:
        words = self.vocabulary | {fold(w).lower() for w in vocabulary} | ordinary_words(text)
        trie = copy.deepcopy(self.phrases)
        tokens = set(self.known_tokens)
        for name in self._names_under_person_keys(text):
            tokens.update(t for t in self._trie_add(trie, name) if len(t) >= 2)
        tokens = {t for t in tokens if t.lower() not in words}
        tokens |= self._name_tokens_from_runs(text, words)
        text = self._keyed(text)
        text = self._structured(text)
        text = self._addresses(text)
        text, placed = self._person_positions(text)
        text = self._replace_phrases(text, trie)
        return self._replace_names(text, tokens | placed)

    def anonymize_bytes(self, data: bytes, vocabulary: Iterable[str] = ()) -> bytes:
        try:
            return self.anonymize_text(data.decode("utf-8"), vocabulary).encode("utf-8")
        except UnicodeDecodeError:
            return self.anonymize_text(data.decode("latin-1"), vocabulary).encode("latin-1")


def names_from_json(value: object) -> Iterable[str]:
    """Names of people and companies at any depth: person keys, or a bare nome/name beside a CPF, OAB, pole..."""
    if isinstance(value, dict):
        person = any(len(str(k)) <= 80 and PERSON_EVIDENCE.search(str(k)) for k in value)
        for key, item in value.items():
            key = str(key)
            if person_key(key) or (person and len(key) <= 80 and BARE_NAME_KEYS.match(key)):
                if isinstance(item, str):
                    yield item
                elif isinstance(item, list):
                    yield from (i for i in item if isinstance(i, str))
            yield from names_from_json(item)
    elif isinstance(value, list):
        for item in value:
            yield from names_from_json(item)


def ordinary_words(text: str) -> set[str]:
    """Lower-case words outside e-mails and URLs: names almost never show up in lower case anywhere else."""
    text = re.sub(
        r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]+(?:\.[\w-]+)+|https?://\S+|[?&][^\s\"'<>]+", " ", _decode_escapes(text)
    )
    return {fold(w).lower() for w in re.findall(r"(?<![^\W\d_])[a-zà-ÿ]{3,}(?![^\W\d_])", text)}


def vocabulary_from(paths: Iterable[Path]) -> set[str]:
    words: set[str] = set()
    for path in paths:
        files = path.rglob("*") if path.is_dir() else [path]
        for file in files:
            if file.is_file() and file.stat().st_size < 20_000_000:
                words |= ordinary_words(file.read_bytes().decode("utf-8", errors="replace"))

    return words


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--names", type=Path, action="append", default=[], help="file with one known name per line")
    parser.add_argument(
        "--vocabulary", type=Path, action="append", default=[], help="files or folders of ordinary text"
    )
    parser.add_argument("--salt-env", default="ANON_SALT", help="environment variable holding the salt")
    args = parser.parse_args(argv)
    salt = os.environ.get(args.salt_env, "")
    if not salt:
        print(f"set {args.salt_env}: the salt keeps the fakes from being reversed", file=sys.stderr)
        return 2
    names = [
        line.strip() for path in args.names for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    anonymizer = Anonymizer(salt, names, vocabulary_from(args.vocabulary))
    args.target.parent.mkdir(parents=True, exist_ok=True)
    args.target.write_bytes(anonymizer.anonymize_bytes(args.source.read_bytes()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
