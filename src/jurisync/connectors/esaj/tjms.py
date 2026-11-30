"""TJMS's e-SAJ first-instance consultation routes (may require CAPTCHA)."""

PORTAL = "tjms-esaj"
CONSULTATION = "cpopg5"
# The consultation answers with a CAPTCHA: a process is looked up in the account panel first, task lists included.
CAPTCHA = True
# The second-instance consultation by OAB and number: the form of TJSP's cposg, without a CAPTCHA (seen live, 2026-11-30).
APPEALS = {"2g": "cposg5"}
