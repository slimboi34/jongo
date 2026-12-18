Fixtures for the guard's static lints (jongo/guard/_lint.py), shared byte for byte with WebCortex.
They are parsed, never imported. In each <rule>.py, every line the rule must flag ends with
"# expect: <rule>"; every other line of that file must not be flagged by that rule (the unmarked
look-alikes are the negative cases). acme_server.py is the gap-analysis server (PLAN-shared A),
written the way a hurried developer writes one; Jongo's test expects J520 J521 J522 J523 J525 J526.
review_evasions.py and review_programs.py (review round 1) use the same markers for several rules
at once (# expect: shell, program_args); tests/test_review_lint.py checks every marked rule.
review2_evasions.py (review round 2) adds partial/star-import/vars()/methodcaller shells, computed lookups,
io.FileIO, helpers that pass a tool argument on, q % name and model SQL; tests/test_review2_lint.py checks it.
review3_evasions.py (review round 3) adds SQL by keyword (sql=, operation=, sql_script=), execute aliases
(run = db.execute), helpers two and three levels deep and a name = lambda helper; tests/test_review3_lint.py.
