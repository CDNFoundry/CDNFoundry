#!/usr/bin/env python3
"""Qualify real edge-control TLS, certificate provenance and leaf constraints.

Uses the built Compose core for signing, disposable Nginx/PHP containers and
ephemeral test PKI. The PHP upstream
reports only certificate metadata, never rendered UI or private material.
"""
import json
import os
import pathlib
import subprocess
import tempfile
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[2]
COMPOSE = os.environ.get('CDNF_COMPOSE_FILE', 'compose.dev.yml')
NGINX = 'nginx:1.31.11-alpine@sha256:25a0ee122bb000ec1286aa01f6dd34c8e01fb1a2c730e723398c513093cdc2c8'
PHP_IMAGE = 'php:8.5-fpm-alpine@sha256:5773ad51c021843cfb14c27c52b65ac090eb246ff49e46431379dee1b4cefe9c'


def run(*args: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, cwd=ROOT, check=False, text=True, capture_output=True, **kwargs)
    if check and result.returncode:
        raise RuntimeError(f'{args[0]} {args[1]} failed ({result.returncode}): {result.stdout[-1500:]}{result.stderr[-1500:]}')
    return result


def main() -> None:
    name = 'cdnf-mtls-' + uuid.uuid4().hex[:12]
    with tempfile.TemporaryDirectory(prefix=name) as directory:
        target = pathlib.Path(directory)
        target.chmod(0o755)
        (target / 'public').mkdir(mode=0o755)
        (target / 'public/index.php').write_text('''<?php
header('Content-Type: application/json');
if ($_SERVER['REQUEST_METHOD'] === 'POST') {
    echo json_encode(['uri' => $_SERVER['REQUEST_URI'], 'bytes' => strlen(file_get_contents('php://input'))]);
    return;
}
$certificate = rawurldecode($_SERVER['HTTP_X_EDGE_CERTIFICATE_PEM'] ?? '');
echo json_encode(['verify' => $_SERVER['HTTP_X_EDGE_CERTIFICATE_VERIFY'] ?? '',
    'serial' => $_SERVER['HTTP_X_EDGE_CERTIFICATE_SERIAL'] ?? '',
    'secret' => $_SERVER['HTTP_X_EDGE_PROXY_SECRET'] ?? '',
    'fingerprint' => $certificate === '' ? null : openssl_x509_fingerprint($certificate, 'sha256')]);
''')
        run('openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '2', '-subj', '/CN=Edge Identity CA',
            '-addext', 'basicConstraints=critical,CA:TRUE,pathlen:0', '-addext', 'keyUsage=critical,keyCertSign,cRLSign',
            '-keyout', str(target / 'ca.key'), '-out', str(target / 'ca.crt'))
        run('openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=edge-control',
            '-addext', 'subjectAltName=DNS:edge-control', '-keyout', str(target / 'server.key'), '-out', str(target / 'server.csr'))
        run('openssl', 'x509', '-req', '-in', str(target / 'server.csr'), '-CA', str(target / 'ca.crt'),
            '-CAkey', str(target / 'ca.key'), '-set_serial', '100', '-days', '1', '-copy_extensions', 'copy', '-out', str(target / 'server.crt'))
        proxy_secret = uuid.uuid4().hex + uuid.uuid4().hex
        (target / 'edge-proxy-secret.conf').write_text(f'fastcgi_param HTTP_X_EDGE_PROXY_SECRET "{proxy_secret}";\n')
        edge_id = '00000000-0000-4000-8000-000000000001'
        run('openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN='+edge_id,
            '-keyout', str(target / 'client.key'), '-out', str(target / 'client.csr'))
        # Call the actual first-party signer against ephemeral CA material.
        signer = target / 'sign.php'
        signer.write_text('''<?php
require '/app/vendor/autoload.php';
$app = new Illuminate\\Foundation\\Application('/app');
$app->detectEnvironment(fn () => 'qualification');
$app->instance('config', new Illuminate\\Config\\Repository(['edge' => [
    'identity_ca_certificate' => __DIR__.'/ca.crt', 'identity_ca_private_key' => __DIR__.'/ca.key',
    'identity_ca_private_key_passphrase' => '', 'identity_validity_days' => 2,
]]));
$result = App\\Support\\EdgeCertificateAuthority::sign(file_get_contents(__DIR__.'/client.csr'), '00000000-0000-4000-8000-000000000001');
file_put_contents(__DIR__.'/client.crt', $result['certificate']);
echo json_encode(['serial' => $result['serial'], 'fingerprint' => openssl_x509_fingerprint($result['certificate'], 'sha256')]);
''')
        identity = json.loads(run(
            'docker', 'compose', '-f', COMPOSE, 'run', '--rm', '--no-deps',
            '--user', f'{os.getuid()}:{os.getgid()}', '--entrypoint', 'php',
            '--volume', f'{target}:/fixture', 'core', '/fixture/sign.php',
        ).stdout)
        run('openssl', 'verify', '-purpose', 'sslclient', '-CAfile', str(target / 'ca.crt'), str(target / 'client.crt'))
        run('openssl', 'req', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=forged-edge',
            '-keyout', str(target / 'forged.key'), '-out', str(target / 'forged.csr'))
        run('openssl', 'x509', '-req', '-in', str(target / 'forged.csr'), '-CA', str(target / 'client.crt'),
            '-CAkey', str(target / 'client.key'), '-set_serial', '101', '-days', '1', '-out', str(target / 'forged.crt'))
        forged = run('openssl', 'verify', '-CAfile', str(target / 'ca.crt'), '-untrusted', str(target / 'client.crt'), str(target / 'forged.crt'), check=False)
        assert forged.returncode != 0 and 'invalid CA certificate' in forged.stderr, forged.stderr
        # The authority is being replaced: the listener trusts both, and the control plane issues from the next one.
        run('openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:prime256v1', '-nodes', '-days', '2', '-subj', '/CN=Edge Identity CA next',
            '-addext', 'basicConstraints=critical,CA:TRUE,pathlen:0', '-addext', 'keyUsage=critical,keyCertSign,cRLSign',
            '-keyout', str(target / 'next.key'), '-out', str(target / 'next.crt'))
        (target / 'both.crt').write_text((target / 'ca.crt').read_text() + (target / 'next.crt').read_text())
        replacement = target / 'sign-next.php'
        replacement.write_text(signer.read_text().replace("__DIR__.'/ca.crt'", "__DIR__.'/both.crt'").replace("/client.crt'", "/moved.crt'").replace(
            "'identity_validity_days' => 2,", "'identity_validity_days' => 2, 'identity_issuer' => 'next', 'identity_next_ca_private_key' => __DIR__.'/next.key', 'identity_next_ca_private_key_passphrase' => '',"))
        moved = json.loads(run(
            'docker', 'compose', '-f', COMPOSE, 'run', '--rm', '--no-deps',
            '--user', f'{os.getuid()}:{os.getgid()}', '--entrypoint', 'php',
            '--volume', f'{target}:/fixture', 'core', '/fixture/sign-next.php',
        ).stdout)
        run('openssl', 'verify', '-purpose', 'sslclient', '-CAfile', str(target / 'next.crt'), str(target / 'moved.crt'))
        (target / 'trusted.crt').write_text((target / 'ca.crt').read_text())
        for key in target.glob('*.key'):
            key.chmod(0o600)
        run('docker', 'network', 'create', name)
        try:
            run('docker', 'run', '-d', '--name', name+'-php', '--network', name, '--network-alias', 'core-fpm',
                '--memory', '256m', '--mount', f'type=bind,source={target / "public"},target=/app/public,readonly', PHP_IMAGE)
            run('docker', 'run', '-d', '--name', name+'-nginx', '--network', name, '--memory', '128m',
                '-p', '127.0.0.1::8443', '-p', '127.0.0.1::8080',
                '-v', f'{target / "public"}:/app/public:ro',
                '-v', f'{ROOT / "docker/nginx/edge-control.conf"}:/etc/nginx/conf.d/edge-control.conf:ro',
                '-v', f'{ROOT / "docker/nginx/default.conf"}:/etc/nginx/conf.d/default.conf:ro',
                '-v', f'{target / "server.crt"}:/run/secrets/edge-control-server.crt:ro',
                '-v', f'{target / "server.key"}:/run/secrets/edge-control-server.key:ro',
                '-v', f'{target / "trusted.crt"}:/run/secrets/edge-identity-ca.crt:ro',
                '-v', f'{target / "edge-proxy-secret.conf"}:/run/secrets/edge-proxy-secret.conf:ro', NGINX)
            run('docker', 'exec', name+'-nginx', 'nginx', '-t')
            ports = {p: run('docker', 'port', name+'-nginx', p+'/tcp').stdout.strip().rsplit(':', 1)[1] for p in ('8080', '8443')}
            port = ports['8443']
            common = ('curl', '--noproxy', '*', '-sS', '--retry', '10', '--retry-connrefused', '--retry-delay', '1', '--max-time', '10',
                      '--resolve', f'edge-control:{port}:127.0.0.1', '--cacert', str(target / 'ca.crt'))
            assert run(*common, '-o', '/dev/null', '-w', '%{http_code}', f'https://edge-control:{port}/mtls-health').stdout == '401'
            client = (*common, '--cert', str(target / 'client.crt'), '--key', str(target / 'client.key'))
            assert run(*client, f'https://edge-control:{port}/mtls-health').stdout == 'ok\n'
            spoof = ('-H', 'X-Edge-Certificate-Verify: SUCCESS', '-H', 'X-Edge-Certificate-Serial: spoofed', '-H', 'X-Edge-Certificate-Pem: spoofed', '-H', 'X-Edge-Proxy-Secret: spoofed')
            actual = json.loads(run(*client, *spoof, f'https://edge-control:{port}/edge/v1/probe').stdout)
            assert actual == {'verify': 'SUCCESS', **identity, 'secret': proxy_secret}, actual
            anonymous = json.loads(run(*common, *spoof, f'https://edge-control:{port}/edge/v1/probe').stdout)
            assert anonymous['verify'] != 'SUCCESS' and anonymous['fingerprint'] is None and anonymous['secret'] == proxy_secret, anonymous
            # Only usage reports of a verified edge may be large.
            (target / 'report').write_bytes(b'x' * 1_048_576)
            (target / 'oversized').write_bytes(b'x' * 5_242_880)
            def post(command: tuple[str, ...], path: str, body: str) -> tuple[str, str]:
                out = run(*command, '-o', str(target / 'answer'), '-w', '%{http_code}', '-X', 'POST',
                          '--data-binary', f'@{target / body}', f'https://edge-control:{port}{path}').stdout
                return out, (target / 'answer').read_text()
            status, answer = post(client, '/edge/v1/usage/reports', 'report')
            assert status == '200' and json.loads(answer) == {'uri': '/edge/v1/usage/reports', 'bytes': 1_048_576}, (status, answer[:300])
            assert post(common, '/edge/v1/usage/reports', 'report')[0] == '401'
            assert post(client, '/edge/v1/usage/reports', 'oversized')[0] == '413'
            assert post(client, '/edge/v1/probe', 'report')[0] == '413'
            # Each step of a replacement, as Fleet deploys it: the file changes and the listener restarts.
            new_client = (*common, '--cert', str(target / 'moved.crt'), '--key', str(target / 'client.key'))

            def accepted(authorities: str) -> tuple[bool, bool]:
                (target / 'trusted.crt').write_text((target / authorities).read_text())
                run('docker', 'restart', '-t', '5', name+'-nginx')
                restarted = run('docker', 'port', name+'-nginx', '8443/tcp').stdout.strip().rsplit(':', 1)[1]
                return tuple(run(*(part.replace(port, restarted) if 'edge-control' in part else part for part in command), '--retry-all-errors',
                                 '-o', '/dev/null', '-w', '%{http_code}', f'https://edge-control:{restarted}/mtls-health').stdout == '200' for command in (client, new_client))

            assert accepted('ca.crt') == (True, False)
            assert accepted('both.crt') == (True, True), 'while the authority is replaced, both identities work'
            assert accepted('next.crt') == (False, True), 'after the last step the old authority opens nothing'
            ports = {p: run('docker', 'port', name+'-nginx', p+'/tcp').stdout.strip().rsplit(':', 1)[1] for p in ('8080', '8443')}
            current = (*common[:-4], '--resolve', f'edge-control:{ports["8443"]}:127.0.0.1', '--cacert', str(target / 'ca.crt'), '--cert', str(target / 'moved.crt'), '--key', str(target / 'client.key'))
            seen = json.loads(run(*current, f'https://edge-control:{ports["8443"]}/edge/v1/probe').stdout)
            assert seen == {'verify': 'SUCCESS', **moved, 'secret': proxy_secret}, seen
            ordinary = json.loads(run('curl', '--noproxy', '*', '-sS', *spoof, f'http://127.0.0.1:{ports["8080"]}/api/probe').stdout)
            assert ordinary == {'verify': '', 'serial': '', 'secret': '', 'fingerprint': None}, ordinary
            denied = run('curl', '--noproxy', '*', '-sS', '-o', '/dev/null', '-w', '%{http_code}', *spoof, f'http://127.0.0.1:{ports["8080"]}/edge/v1/probe').stdout
            assert denied == '404', denied
            print(json.dumps({'qualification': 'edge_mtls', 'environment': name, 'nginx_image': NGINX, 'php_image': PHP_IMAGE,
                              'tls_client_identity': 'passed', 'header_overwrite_and_clear': 'passed', 'leaf_cannot_sign_identity': 'passed', 'ordinary_ingress_denied': 'passed', 'usage_report_size': 'passed', 'authority_replacement': 'passed'}))
        finally:
            for suffix in ('-nginx', '-php'):
                run('docker', 'rm', '-f', name+suffix, check=False)
            run('docker', 'network', 'rm', name, check=False)


if __name__ == '__main__':
    main()
