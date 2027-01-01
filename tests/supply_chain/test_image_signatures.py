"""The list of upstream image signers is complete, and the check refuses what it must. Nothing here uses the network."""
import importlib.util
import json
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('image_signatures', ROOT / 'scripts/ci/image_signatures.py')
signatures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(signatures)
DIGEST = 'sha256:' + '0123456789abcdef' * 4


class SignerListTests(unittest.TestCase):
    def test_every_pinned_upstream_repository_is_listed_once(self):
        found = signatures.pins()
        self.assertGreater(len(found), 20)
        self.assertEqual([], signatures.problems(found, json.loads(signatures.LIST.read_text())))

    def test_each_signer_is_one_exact_workflow(self):
        for name, signer in json.loads(signatures.LIST.read_text())['signed'].items():
            self.assertRegex(signer['identity'], r'^\^https://github\\\.com/[\w./\\-]+@refs/.+\$$', name)
            self.assertEqual('https://token.actions.githubusercontent.com', signer['issuer'])
            re.compile(signer['identity'])

    def test_a_new_an_old_and_a_double_entry_are_reported(self):
        known = {'signed': {'a/b': {}}, 'unsigned': {'a/b': '', 'old/one': ''}, 'not_checked': {}}
        reported = signatures.problems({('a/b', DIGEST): '1', ('new/one', DIGEST): '1'}, known)
        self.assertEqual(['new/one', 'old/one', 'a/b'], [line.split(':')[0] for line in reported])

    def test_pins_are_read_from_compose_dockerfiles_and_scripts(self):
        text = f'image: prom/prometheus:v3@{DIGEST}\nFROM alpine@{DIGEST} AS x\n"quay.io/coreos/etcd:v3.6.11@{DIGEST}"\nghcr.io/cdnfoundry/core@{DIGEST}\nx/y:1@sha256:{"a" * 64}'
        self.assertEqual({('prom/prometheus', DIGEST): 'v3', ('alpine', DIGEST): '', ('quay.io/coreos/etcd', DIGEST): 'v3.6.11'}, signatures.parse(text))


class VerifyTests(unittest.TestCase):
    def answer(self, code, error=''):
        self.calls = []

        def run(*arguments):
            self.calls.append(arguments)
            return SimpleNamespace(returncode=code, stderr=error)

        with patch.object(signatures, 'cosign', run), patch.object(signatures.time, 'sleep'):
            return signatures.verify('a/b@' + DIGEST, '^x$', 'https://issuer')[0]

    def test_another_signer_is_refused_at_once(self):
        self.assertEqual('refused', self.answer(10, 'Error: no matching signatures: none of the expected identities matched'))
        self.assertEqual(1, len(self.calls))

    def test_a_missing_signature_is_not_a_pass(self):
        self.assertEqual('unsigned', self.answer(10, 'Error: no signatures found'))

    def test_a_network_problem_is_tried_again_and_then_fails(self):
        self.assertEqual('unreachable', self.answer(1, 'Error: GET https://registry: 503'))
        self.assertEqual(3, len(self.calls))

    def test_the_trusted_root_of_the_repository_is_used(self):
        self.assertEqual('verified', self.answer(0))
        self.assertIn(signatures.TRUSTED_ROOT, self.calls[0])
        self.assertTrue((ROOT / signatures.TRUSTED_ROOT).is_file())


if __name__ == '__main__':
    unittest.main()
