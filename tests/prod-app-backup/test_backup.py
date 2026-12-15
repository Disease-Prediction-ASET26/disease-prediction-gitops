import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

try:
    __import__("oci")
except ModuleNotFoundError:
    class KmsDetails:
        def __init__(self, **values):
            self.__dict__.update(values)

    oci_stub = types.ModuleType("oci")
    oci_stub.key_management = types.SimpleNamespace(models=types.SimpleNamespace(
        EncryptDataDetails=KmsDetails, DecryptDataDetails=KmsDetails))
    sys.modules["oci"] = oci_stub

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/backup-prod-app-database.py"
spec = importlib.util.spec_from_file_location("prod_backup", SCRIPT)
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


class FakeKms:
    def __init__(self):
        self.key = AESGCM.generate_key(bit_length=256)

    def encrypt(self, details):
        nonce = os.urandom(12)
        plaintext = backup.unb64(details.plaintext)
        wrapped = nonce + AESGCM(self.key).encrypt(nonce, plaintext, None)
        return mock.Mock(data=mock.Mock(ciphertext=backup.b64(wrapped)))

    def decrypt(self, details):
        wrapped = backup.unb64(details.ciphertext)
        plaintext = AESGCM(self.key).decrypt(wrapped[:12], wrapped[12:], None)
        return mock.Mock(data=mock.Mock(plaintext=backup.b64(plaintext)))


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.kms = FakeKms()
        self.dump = b"PGDMP" + b"unit-test-fixture"

    def make_backup(self, path):
        parts = backup.encrypt_dump(self.dump, self.kms, "fake")
        backup.write_new(path, *parts)
        return parts

    def test_production_database_and_aad_are_explicit_and_environment_specific(self):
        self.assertEqual(backup.DATABASE, "disease_prediction_prod")
        self.assertEqual(backup.AAD, b"pocket-doc.prod-app-database.v1")
        self.assertNotEqual(backup.AAD, b"pocket-doc.dev-app-database.v1")

    def test_encrypted_round_trip_tampering_and_wrong_aad(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "backup.enc"
            self.make_backup(path)
            blob = backup.read_backup(path)
            self.assertNotIn(self.dump, blob)
            self.assertEqual(backup.decrypt_dump(blob, self.kms, "fake"), self.dump)

            tampered = bytearray(blob)
            tampered[-1] ^= 1
            with self.assertRaises(InvalidTag):
                backup.decrypt_dump(tampered, self.kms, "fake")

            original_aad = backup.AAD
            try:
                backup.AAD = b"pocket-doc.dev-app-database.v1"
                with self.assertRaises(InvalidTag):
                    backup.decrypt_dump(blob, self.kms, "fake")
            finally:
                backup.AAD = original_aad

    def test_wrong_key_and_invalid_format_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "backup.enc"
            self.make_backup(path)
            with self.assertRaises(InvalidTag):
                backup.decrypt_dump(backup.read_backup(path), FakeKms(), "fake")
        with self.assertRaises(RuntimeError):
            backup.decrypt_dump(b"not a production envelope", self.kms, "fake")
        with self.assertRaises(RuntimeError):
            backup.encrypt_dump(b"not a PostgreSQL archive", self.kms, "fake")

    def test_output_is_private_exclusive_and_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "backup.enc"
            parts = backup.encrypt_dump(self.dump, self.kms, "fake")
            backup.write_new(output, *parts)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            original = output.read_bytes()
            with self.assertRaises(FileExistsError):
                backup.write_new(output, *parts)
            self.assertEqual(output.read_bytes(), original)

    def test_symlink_input_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target.enc"
            target.write_bytes(b"not used")
            link = Path(directory) / "backup.enc"
            link.symlink_to(target)
            with self.assertRaises(OSError):
                backup.read_backup(link)

    def test_dump_only_targets_the_production_database(self):
        cluster = b'{"status":{"currentPrimary":"postgres-1"}}'
        with mock.patch.object(backup, "run", return_value=cluster):
            with mock.patch.object(backup, "bounded_dump", return_value=bytearray(self.dump)) as runner:
                self.assertEqual(backup.dump_prod_database(), self.dump)
        command = runner.call_args.args[0]
        remote = command[-1]
        self.assertIn("SELECT current_database()", remote)
        self.assertIn("[ \"$db\" = disease_prediction_prod ]", remote)
        self.assertIn("--dbname disease_prediction_prod", remote)
        self.assertNotIn("disease_prediction_dev", remote)
        self.assertNotIn("-t", command)

    def test_bad_primary_and_dump_are_rejected(self):
        with mock.patch.object(backup, "run", return_value=b'{"status":{"currentPrimary":"other-1"}}'):
            with self.assertRaises(RuntimeError):
                backup.dump_prod_database()
        with mock.patch.object(backup, "run", return_value=b'{"status":{"currentPrimary":"postgres-1"}}'):
            with mock.patch.object(backup, "bounded_dump", return_value=b"bad"):
                with self.assertRaises(RuntimeError):
                    backup.dump_prod_database()

    def test_dump_size_is_bounded_while_streaming(self):
        with mock.patch.object(backup, "MAX_DUMP_SIZE", 100):
            with self.assertRaises(RuntimeError):
                backup.bounded_dump(["python3", "-c", "import sys; sys.stdout.buffer.write(b'x'*101)"])
            result = backup.bounded_dump(["python3", "-c", "print('small')"])
            self.assertIsInstance(result, bytearray)
            self.assertEqual(result, b"small\n")

    def test_restore_is_network_isolated_bounded_and_cleans_up_on_failure(self):
        with mock.patch.object(backup, "run", side_effect=[b"container", b"", RuntimeError("failure")]) as runner:
            with mock.patch.object(backup.subprocess, "run", return_value=mock.Mock(returncode=0)) as process:
                with self.assertRaises(RuntimeError):
                    backup.verify_restore(self.dump)
        args = runner.call_args_list[0].args[0]
        self.assertIn("--pull", args)
        self.assertEqual(args[args.index("--pull") + 1], "never")
        self.assertIn("--network", args)
        self.assertEqual(args[args.index("--network") + 1], "none")
        self.assertEqual(args[args.index("--memory") + 1], "512m")
        self.assertEqual(args[args.index("--memory-swap") + 1], "512m")
        self.assertTrue(any(arg.startswith("/var/lib/postgresql:rw,nosuid,nodev,noexec") for arg in args))
        self.assertEqual(process.call_args.args[0][:2], ["docker", "stop"])
        self.assertEqual(runner.call_args_list[-1].kwargs["input_data"], self.dump)


if __name__ == "__main__":
    unittest.main()
