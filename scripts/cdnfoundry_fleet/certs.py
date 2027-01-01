from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Sequence

from .common import RenderError, atomic_json, ensure_mode, utc_now


def run_checked(args: Sequence[str], *, cwd: Path | None = None) -> None:
    try:
        subprocess.run(
            list(args),
            cwd=cwd,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    except FileNotFoundError as exc:
        raise RenderError(f"Required executable not found: {args[0]}") from exc
    except subprocess.CalledProcessError as exc:
        message = exc.stderr.strip() or exc.stdout.strip() or "unknown error"
        raise RenderError(f"Command failed ({args[0]}): {message}") from exc


# The one name every peer certificate carries: a host is admitted by its PoP authority, not by its name.
PEER_NAME = "peer.cdnfoundry.internal"


class PKI:
    """Manage the certificate layout expected by CDNFoundry production Compose.

    The edge identity CA signs agent identities inside the control plane. The edge
    server CA signs the TLS endpoints used by edge-control, edge runtimes and DNS
    API servers. CA private keys remain only in the fleet state directory.
    """

    def __init__(self, root: Path, *, dry_run: bool = False) -> None:
        self.root = root
        self.dry_run = dry_run

    def ensure(self) -> None:
        if self.dry_run:
            return
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        self._ensure_ca("edge-identity-ca", "CDNFoundry Edge Identity CA")
        self._ensure_ca("edge-server-ca", "CDNFoundry Edge Server CA")

    def create_ca(self, stem: str, common_name: str) -> None:
        self._ensure_ca(stem, common_name)

    def identity_authorities(self) -> bytes:
        """The certificate of the identity authority, and the next one below it while it is being replaced."""
        following = self.root / "edge-identity-next-ca.crt"
        return (self.root / "edge-identity-ca.crt").read_bytes() + (following.read_bytes() if following.exists() else b"")

    def _ensure_ca(self, stem: str, common_name: str) -> None:
        key = self.root / f"{stem}.key"
        cert = self.root / f"{stem}.crt"
        if key.exists() != cert.exists():
            raise RenderError(f'Incomplete {stem} CA material; restore its matching key and certificate from Fleet backup. Existing material was retained.')
        if key.exists() and cert.exists():
            self._validate_pair(key, cert, ca=cert)
            ensure_mode(key, 0o600)
            ensure_mode(cert, 0o644)
            return
        if self.dry_run:
            return
        with tempfile.TemporaryDirectory(dir=self.root) as tmp_dir:
            tmp = Path(tmp_dir)
            tmp_key = tmp / key.name
            tmp_cert = tmp / cert.name
            run_checked(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(tmp_key)])
            run_checked(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-new",
                    "-sha256",
                    "-key",
                    str(tmp_key),
                    "-out",
                    str(tmp_cert),
                    "-days",
                    "3650",
                    "-subj",
                    f"/CN={common_name}",
                    "-addext",
                    "basicConstraints=critical,CA:TRUE,pathlen:0",
                    "-addext",
                    "keyUsage=critical,keyCertSign,cRLSign",
                    "-addext",
                    "subjectKeyIdentifier=hash",
                ]
            )
            os.chmod(tmp_key, 0o600)
            os.chmod(tmp_cert, 0o644)
            os.replace(tmp_key, key)
            os.replace(tmp_cert, cert)

    @staticmethod
    def _validate_pair(key: Path, certificate: Path, *, ca: Path) -> None:
        run_checked(["openssl", "verify", "-CAfile", str(ca), str(certificate)])
        run_checked(["openssl", "x509", "-in", str(certificate), "-checkend", "86400", "-noout"])
        public_key = subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout"], check=True, capture_output=True).stdout
        public_certificate = subprocess.run(["openssl", "x509", "-in", str(certificate), "-pubkey", "-noout"], check=True, capture_output=True).stdout
        if public_key != public_certificate:
            raise RenderError("PKI key and certificate do not match; restore matching material from Fleet backup")

    def ensure_node_certificate(self, node: dict[str, object]) -> tuple[Path, Path, Path]:
        self.ensure()
        name = str(node["name"])
        hostname = str(node["hostname"])
        additional_dns_names = sorted({
            str(value) for value in node.get("additional_dns_names", []) if str(value) != hostname
        })
        node_dir = self.root / "nodes" / name
        key = node_dir / "node.key"
        cert = node_dir / "node.crt"
        meta = node_dir / "metadata.json"
        ca = self.root / "edge-server-ca.crt"
        expected = {
            "issuer": "edge-server-ca",
            "name": name,
            "hostname": hostname,
            "additional_dns_names": additional_dns_names,
            "public_ipv4": node.get("public_ipv4"),
            "public_ipv6": node.get("public_ipv6"),
            # Addresses of the private network that peers verify. Absent keeps certificates from before it unchanged.
            **({"additional_ips": node["additional_ips"]} if node.get("additional_ips") else {}),
        }
        if key.exists() and cert.exists() and meta.exists():
            try:
                current = json.loads(meta.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                current = {}
            same = all(current.get(k) == v for k, v in expected.items()) and current.get("additional_ips") == expected.get("additional_ips")
            if same and not self._ends_soon(cert):
                self._validate_pair(key, cert, ca=ca)
                ensure_mode(key, 0o600)
                ensure_mode(cert, 0o644)
                return ca, cert, key
        if self.dry_run:
            return ca, cert, key
        node_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        node_dir.chmod(0o700)
        with tempfile.TemporaryDirectory(dir=node_dir) as tmp_dir:
            tmp = Path(tmp_dir)
            tmp_key = tmp / "node.key"
            tmp_csr = tmp / "node.csr"
            tmp_cert = tmp / "node.crt"
            ext = tmp / "ext.cnf"
            sans = [f"DNS:{hostname}", *(f"DNS:{value}" for value in additional_dns_names)]
            if node.get("public_ipv4"):
                sans.append(f"IP:{node['public_ipv4']}")
            if node.get("public_ipv6"):
                sans.append(f"IP:{node['public_ipv6']}")
            sans += [f"IP:{value}" for value in node.get("additional_ips") or []]
            ext.write_text(
                "basicConstraints=critical,CA:FALSE\n"
                "keyUsage=critical,digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth,clientAuth\n"
                f"subjectAltName={','.join(sans)}\n",
                encoding="utf-8",
            )
            run_checked(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(tmp_key)])
            run_checked(
                ["openssl", "req", "-new", "-sha256", "-key", str(tmp_key), "-out", str(tmp_csr), "-subj", f"/CN={hostname}"]
            )
            run_checked(
                [
                    "openssl",
                    "x509",
                    "-req",
                    "-sha256",
                    "-in",
                    str(tmp_csr),
                    "-CA",
                    str(self.root / "edge-server-ca.crt"),
                    "-CAkey",
                    str(self.root / "edge-server-ca.key"),
                    "-CAcreateserial",
                    "-out",
                    str(tmp_cert),
                    "-days",
                    "825",
                    "-extfile",
                    str(ext),
                ]
            )
            os.chmod(tmp_key, 0o600)
            os.chmod(tmp_cert, 0o644)
            os.replace(tmp_key, key)
            os.replace(tmp_cert, cert)
            expected["issued_at"] = utc_now()
            atomic_json(meta, expected, 0o600)
        return ca, cert, key

    def ensure_telemetry_certificate(self, name: str, *, server_name: str | None = None) -> tuple[Path, Path, Path]:
        """A certificate of the telemetry CA: the hub listener (with its shared name), or a collector that sends to it.

        The CA signs nothing else, so no other certificate of the fleet opens the hub listeners.
        """
        directory = self.root / "telemetry" / (f"{name}.server" if server_name else name)
        ca, key, certificate = self.root / "telemetry-ca.crt", directory / "node.key", directory / "node.crt"
        if self.dry_run:
            return ca, certificate, key
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._ensure_ca("telemetry-ca", "CDNFoundry Telemetry CA")
        if key.exists() and certificate.exists():
            self._validate_pair(key, certificate, ca=ca)
            return ca, certificate, key
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=directory) as tmp_dir:
            tmp = Path(tmp_dir)
            extensions = tmp / "ext.cnf"
            extensions.write_text(
                "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
                + (f"extendedKeyUsage=serverAuth\nsubjectAltName=DNS:{server_name}\n" if server_name else "extendedKeyUsage=clientAuth\n"),
                encoding="utf-8")
            run_checked(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(tmp / "node.key")])
            run_checked(["openssl", "req", "-new", "-sha256", "-key", str(tmp / "node.key"), "-out", str(tmp / "node.csr"), "-subj", f"/CN={name}"])
            run_checked(["openssl", "x509", "-req", "-sha256", "-in", str(tmp / "node.csr"), "-CA", str(ca), "-CAkey", str(self.root / "telemetry-ca.key"),
                         "-CAcreateserial", "-out", str(tmp / "node.crt"), "-days", "825", "-extfile", str(extensions)])
            os.chmod(tmp / "node.key", 0o600)
            os.chmod(tmp / "node.crt", 0o644)
            os.replace(tmp / "node.key", key)
            os.replace(tmp / "node.crt", certificate)
        return ca, certificate, key

    def ensure_peer_certificate(self, pop: str, name: str, members: list[str]) -> tuple[Path, Path, Path]:
        """The authority of one PoP's peer hop and this host's certificate from it.

        Each PoP has its own authority, so a host of another PoP is refused. It is replaced when a host leaves the PoP,
        so a certificate that host still holds is refused once the others are redeployed.
        """
        return self._hop_certificate(self.root / "peer" / re.sub(r"[^A-Za-z0-9_.-]", "_", pop), name, members)

    def ensure_tier_certificate(self, name: str, members: list[str]) -> tuple[Path, Path, Path]:
        """The one authority of the regional cache tier and an edge host's certificate from it, replaced when a host is removed from the fleet."""
        return self._hop_certificate(self.root / "cache-tier", name, members)

    def _hop_certificate(self, root: Path, name: str, members: list[str]) -> tuple[Path, Path, Path]:
        ca, ca_key, record = root / "ca.crt", root / "ca.key", root / "members.json"
        certificate, key = root / f"{name}.crt", root / f"{name}.key"
        if self.dry_run:
            return ca, certificate, key
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            known = set(json.loads(record.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            known = set()
        if not ca.exists() or not ca_key.exists() or known - set(members) or not self._lasts(ca):
            for stale in root.glob("*.crt"):
                stale.unlink()
            with tempfile.TemporaryDirectory(dir=root) as tmp_dir:
                tmp = Path(tmp_dir)
                run_checked(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(tmp / "ca.key")])
                run_checked(["openssl", "req", "-x509", "-new", "-sha256", "-key", str(tmp / "ca.key"), "-out", str(tmp / "ca.crt"),
                             "-days", "3650", "-subj", "/CN=CDNFoundry peer authority",
                             "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                             "-addext", "subjectKeyIdentifier=hash"])
                os.chmod(tmp / "ca.key", 0o600)
                os.replace(tmp / "ca.key", ca_key)
                os.replace(tmp / "ca.crt", ca)
        atomic_json(record, sorted(members), 0o600)
        if not certificate.exists() or not key.exists() or not self._lasts(certificate):
            with tempfile.TemporaryDirectory(dir=root) as tmp_dir:
                tmp = Path(tmp_dir)
                (tmp / "ext.cnf").write_text(
                    "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                    f"extendedKeyUsage=serverAuth,clientAuth\nsubjectAltName=DNS:{PEER_NAME}\n", encoding="utf-8")
                run_checked(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(tmp / "node.key")])
                run_checked(["openssl", "req", "-new", "-sha256", "-key", str(tmp / "node.key"), "-out", str(tmp / "node.csr"), "-subj", f"/CN={PEER_NAME}"])
                run_checked(["openssl", "x509", "-req", "-sha256", "-in", str(tmp / "node.csr"), "-CA", str(ca), "-CAkey", str(ca_key),
                             "-CAcreateserial", "-out", str(tmp / "node.crt"), "-days", "825", "-extfile", str(tmp / "ext.cnf")])
                os.chmod(tmp / "node.key", 0o600)
                os.replace(tmp / "node.key", key)
                os.replace(tmp / "node.crt", certificate)
        return ca, certificate, key

    @staticmethod
    def _lasts(certificate: Path) -> bool:
        """Whether a certificate is still valid in thirty days."""
        return subprocess.run(["openssl", "x509", "-in", str(certificate), "-checkend", str(30 * 86400), "-noout"], capture_output=True).returncode == 0

    @classmethod
    def _ends_soon(cls, certificate: Path) -> bool:
        """A damaged file is not a certificate that ends: it is refused, never replaced."""
        readable = subprocess.run(["openssl", "x509", "-in", str(certificate), "-noout"], capture_output=True).returncode == 0
        return readable and not cls._lasts(certificate)

    def copy_node_material(self, node: dict[str, object], destination: Path, *, include_private_key: bool = True) -> None:
        server_ca, cert, key = self.ensure_node_certificate(node)
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.dry_run:
            return

        # Generic names preserve backwards compatibility with older generated bundles.
        shutil.copy2(server_ca, destination / "edge-server-ca.crt")
        shutil.copy2(server_ca, destination / "fleet-ca.crt")
        shutil.copy2(cert, destination / "node.crt")
        if include_private_key:
            shutil.copy2(key, destination / "node.key")

        if str(node.get("role")) in {"control", "application"}:
            (destination / "edge-identity-ca.crt").write_bytes(self.identity_authorities())
            shutil.copy2(self.root / "edge-identity-ca.key", destination / "edge-identity-ca.key")
            if (self.root / "edge-identity-next-ca.key").exists():
                shutil.copy2(self.root / "edge-identity-next-ca.key", destination / "edge-identity-next-ca.key")
        elif str(node.get("role")) in {"edge", "dns-edge", "hub"}:
            # The public certificate only: hosts check hub certificates with it, and hubs check agent certificates.
            (destination / "edge-identity-ca.crt").write_bytes(self.identity_authorities())

        for path in destination.iterdir():
            path.chmod(0o600 if path.suffix == ".key" else 0o644)
