Fixtures for the guard's static lints (jongo/guard/_lint.py), shared byte for byte with WebCortex.
They are parsed, never imported. In each <rule>.py, every line the rule must flag ends with
"# expect: <rule>"; every other line of that file must not be flagged by that rule (the unmarked
look-alikes are the negative cases). acme_server.py is the gap-analysis server (PLAN-shared A),
written the way a hurried developer writes one; Jongo's test expects J520 J521 J522 J523 J525 J526.
