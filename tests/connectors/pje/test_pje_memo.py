"""The per-session process memo (search and KZ) forgets expired processes and keeps a bounded number."""

from jurisync.connectors.pje import kz_search


def test_expired_and_oldest_processes_are_dropped():
    entries = {}
    kz_search.memo_store(entries, "old", (0.0, "a"))
    kz_search.memo_store(entries, "fresh", (kz_search.MEMO_SECONDS, "b"))
    kz_search.memo_store(entries, "new", (kz_search.MEMO_SECONDS + 1, "c"))
    assert list(entries) == ["fresh", "new"]
    for n in range(kz_search.MEMO_PROCESSES + 5):
        kz_search.memo_store(entries, str(n), (kz_search.MEMO_SECONDS + 2, n))
    assert len(entries) == kz_search.MEMO_PROCESSES
    assert list(entries)[-1] == str(kz_search.MEMO_PROCESSES + 4)
    kz_search.memo_store(entries, "5", (kz_search.MEMO_SECONDS + 3, "again"))  # a process read again becomes the newest
    assert list(entries)[-1] == "5" and entries["5"][1] == "again"
