import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

tmp = tempfile.TemporaryDirectory()
os.environ['APP_ENV'] = 'dev'
os.environ['DB_PATH'] = str(Path(tmp.name) / 'test.db')
os.environ['MEDIA_DIR'] = str(Path(tmp.name) / 'media')

from starlette.testclient import TestClient
from app import main
from app.auth import AuthError, TgUser, verify_init_data
from app.db import insert_entry


class SecurityTests(unittest.TestCase):
    def setUp(self):
        main._limits.clear()
        self.client = TestClient(main.app)

    def test_private_photo_requires_owner(self):
        name = 'a' * 32 + '.jpg'
        (main.MEDIA_DIR / name).write_bytes(b'photo')
        insert_entry(12, {'ts': '2026-01-01T00:00:00Z', 'photo_paths': [name]})
        with patch.object(main, 'user_from_request', return_value=TgUser(13)):
            self.assertEqual(self.client.get('/media/' + name).status_code, 404)
        with patch.object(main, 'user_from_request', return_value=TgUser(12)):
            response = self.client.get('/media/' + name)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['cache-control'], 'private, no-store')
        with patch.object(main, 'user_from_request', side_effect=AuthError('unauthorized')):
            self.assertEqual(self.client.get('/media/' + name).status_code, 401)

    def test_rate_limits_are_per_user(self):
        with patch.object(main, 'user_from_request', return_value=TgUser(12)):
            for _ in range(30):
                self.assertEqual(self.client.post('/api/client-error', json={'category': 'client_entry_network'}).status_code, 200)
            self.assertEqual(self.client.post('/api/client-error', json={'category': 'client_entry_network'}).status_code, 429)
        with patch.object(main, 'user_from_request', return_value=TgUser(13)):
            self.assertEqual(self.client.post('/api/client-error', json={'category': 'client_entry_network'}).status_code, 200)

    def test_request_size_and_invalid_photo(self):
        self.assertEqual(self.client.post('/api/report', content=b'x' * (1024 * 1024 + 1)).status_code, 413)
        with patch.object(main, 'user_from_request', return_value=TgUser(12)):
            response = self.client.post('/api/report', content=iter([b'x' * (1024 * 1024 + 1)]))
            self.assertEqual(response.status_code, 413)
        with patch.object(main, 'user_from_request', return_value=TgUser(12)):
            response = self.client.post('/api/entries', data={'payload': '{}'}, files={'photos': ('bad.html', b'<html>', 'text/html')})
            self.assertEqual(response.status_code, 400)

    def test_duplicate_auth_parameters_rejected(self):
        with self.assertRaises(AuthError):
            verify_init_data('hash=a&hash=b')


if __name__ == '__main__':
    unittest.main()
