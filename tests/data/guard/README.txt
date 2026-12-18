Test-only TLS material for tests/test_guard_http.py (generated 2026-11-24, valid 20 years).
ca.pem: a throwaway CA (its key was deleted after signing). localhost-bundle.pem: a server
certificate for DNS:localhost only (no IP address), followed by its private key. The key
protects nothing: it exists so the tests can run a local HTTPS server that the guard's client
verifies by name while connecting to 127.0.0.1.
