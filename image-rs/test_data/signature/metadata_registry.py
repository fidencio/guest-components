# Copyright (c) 2026 Confidential Containers Contributors
# SPDX-License-Identifier: Apache-2.0

"""Loopback TLS registry for the metadata-only verification test; no image data."""

import base64
import hashlib
import http.server
import json
from pathlib import Path
import platform
import ssl
import subprocess
import sys

root = Path(sys.argv[1])


def openssl(*args, data=None):
    return subprocess.run(
        ["openssl", *args], input=data, capture_output=True, check=True
    ).stdout


openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        "-keyout", str(root / "tls.key"), "-out", str(root / "tls.pem"))
for name in ("publisher", "other"):
    openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-out", str(root / (name + ".key")))
    public = openssl("pkey", "-in", str(root / (name + ".key")), "-pubout")
    (root / (name + ".pub")).write_bytes(public)


def encode(value):
    return json.dumps(value, separators=(",", ":")).encode()


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def descriptor(raw, media):
    return {"mediaType": media, "digest": digest(raw), "size": len(raw)}


layer = b"Image layer bytes must never be fetched by metadata verification"
config = encode({"architecture": "arm64" if platform.machine() == "aarch64" else "amd64",
                 "os": "linux", "rootfs": {"type": "layers", "diff_ids": [digest(layer)]}})
manifest_type = "application/vnd.oci.image.manifest.v1+json"
index_type = "application/vnd.oci.image.index.v1+json"
manifest = encode({"schemaVersion": 2, "mediaType": manifest_type,
                   "config": descriptor(config, "application/vnd.oci.image.config.v1+json"),
                   "layers": [descriptor(layer, "application/vnd.oci.image.layer.v1.tar")]})
child = descriptor(manifest, manifest_type)
child["platform"] = {"architecture": json.loads(config)["architecture"], "os": "linux"}
index = encode({"schemaVersion": 2, "mediaType": index_type, "manifests": [child]})


class Registry(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        mode = (root / "mode").read_text() if (root / "mode").exists() else "valid"
        raw, media = None, "application/octet-stream"
        name = self.path.rsplit("/", 1)[-1]
        if self.path == "/v2/":
            raw = b"{}"
        elif "/manifests/" in self.path:
            if name in signature_manifests:
                raw, media = signature_manifests[name], manifest_type
            elif name == digest(manifest):
                raw, media = manifest, manifest_type
            elif name == digest(index):
                raw, media = index, index_type
            elif name.startswith("sha256-") and name.endswith(".sig") and mode != "unsigned":
                subject = "sha256:" + name[7:-4]
                payload = encode({"critical": {"identity": {"docker-reference": repository},
                    "image": {"docker-manifest-digest": digest(b"other image") if mode == "wrong-digest" else subject},
                    "type": "cosign container image signature"}, "optional": None})
                signature = openssl("dgst", "-sha256", "-sign", str(root / "publisher.key"), data=payload)
                if mode == "bad-signature":
                    signature = bytes([signature[0] ^ 1]) + signature[1:]
                desc = descriptor(payload, "application/vnd.dev.cosign.simplesigning.v1+json")
                desc["annotations"] = {"dev.cosignproject.cosign/signature": base64.b64encode(signature).decode()}
                raw, media = encode({"schemaVersion": 2, "mediaType": manifest_type,
                    "config": descriptor(b"{}", "application/vnd.oci.image.config.v1+json"), "layers": [desc]}), manifest_type
                blobs[digest(payload)] = payload
                signature_manifests[digest(raw)] = raw
        elif "/blobs/" in self.path:
            raw = blobs.get(name)
            if name == digest(config) and mode == "bad-config":
                raw = config + b" "
            if name == digest(layer):
                (root / "image-layer-requested").write_text("verification downloaded image data")
        if "/blobs/" in self.path and raw is None:
            raw = blobs.get(name)
        if raw is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Docker-Content-Digest", digest(raw))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)


blobs = {digest(config): config, digest(b"{}"): b"{}"}
signature_manifests = {}
server = http.server.HTTPServer(("127.0.0.1", 0), Registry)
repository = "127.0.0.1:%d/image" % server.server_port
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(root / "tls.pem", root / "tls.key")
server.socket = context.wrap_socket(server.socket, server_side=True)
print(json.dumps({"repository": repository, "manifest": digest(manifest),
                  "index": digest(index), "config": digest(config), "layer": digest(layer)}), flush=True)
server.serve_forever()
