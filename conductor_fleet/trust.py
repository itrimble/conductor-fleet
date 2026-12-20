"""Use a host's certificate bundle if a frozen OpenSSL has no default roots."""
import os
from pathlib import Path
import ssl
import sys


def https_context():
    context = ssl.create_default_context()
    if not getattr(sys, "frozen", False) or {"SSL_CERT_FILE", "SSL_CERT_DIR"}.intersection(os.environ):
        return context
    if context.cert_store_stats()["x509_ca"]:
        return context
    # The build host's absolute OpenSSL path may not exist on the destination.
    # Never change hostname checking or relax the default verification mode.
    if sys.platform == "darwin":
        candidates = ["/etc/ssl/cert.pem"]
    elif sys.platform.startswith("linux"):
        candidates = ["/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                      "/etc/ssl/cert.pem", "/etc/ssl/ca-bundle.pem"]
    else:
        candidates = []
    for bundle in candidates:
        if Path(bundle).is_file():
            context.load_verify_locations(cafile=bundle)
            break
    return context
