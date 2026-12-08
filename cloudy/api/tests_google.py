import time
from unittest import mock

import jwt
from constance.test import override_config
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth.models import User
from django.test import override_settings

from cloudy.accounts.models import UserProfile
from cloudy.api.tests_account import ApiTestCase

CLIENT_ID = "1234-web.apps.googleusercontent.com"
GOOGLE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def google_token(key=GOOGLE_KEY, **overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": "google-sub-1",
        "email": "new.pilot@gmail.com",
        "email_verified": True,
        "given_name": "Jeanne",
        "family_name": "Durand",
        "picture": "https://lh3.googleusercontent.com/a/photo",
        "iat": now,
        "exp": now + 3600,
    }
    claims.update(overrides)
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(claims, key, algorithm="RS256")


@override_settings(GOOGLE_OAUTH_CLIENT_IDS=[CLIENT_ID])
@override_config(SIGNUP_AUTHORIZED=True)
@mock.patch("cloudy.api.google_identity._signing_key", return_value=GOOGLE_KEY.public_key())
class GoogleSignInTests(ApiTestCase):
    def profile_body(self, **overrides):
        body = {
            "idToken": google_token(),
            "firstName": "jeanne",
            "lastName": "durand",
            "birthDate": "1990-05-17",
            "phoneNumber": "+33612345678",
            "baseAerodrome": "lfpn",
        }
        body.update(overrides)
        return body

    def test_new_pilot_gets_the_google_profile_then_creates_the_account(self, _key):
        resp = self.post("/auth/google", {"idToken": google_token()})
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        self.assertEqual(body["status"], "needs_profile")
        self.assertEqual(
            (body["email"], body["first_name"], body["last_name"]),
            ("new.pilot@gmail.com", "Jeanne", "Durand"),
        )
        self.assertEqual(body["picture_url"], "https://lh3.googleusercontent.com/a/photo")
        self.assertIsNone(body["access_token"])
        self.assertFalse(User.objects.filter(email="new.pilot@gmail.com").exists())

        done = self.post("/auth/google/complete-registration", self.profile_body())
        self.assertEqual(done.status_code, 201, done.content)
        user = User.objects.get(email="new.pilot@gmail.com")
        self.assertTrue(user.is_active)
        self.assertFalse(user.has_usable_password())
        self.assertEqual((user.first_name, user.last_name), ("Jeanne", "DURAND"))
        self.assertEqual(user.userprofile.google_sub, "google-sub-1")
        self.assertEqual(user.userprofile.aerodrom, "LFPN")
        headers = {"HTTP_AUTHORIZATION": f"Bearer {done.json()['access_token']}"}
        self.assertEqual(self.client.get("/api/v1/logbooks", **headers).status_code, 200)

        again = self.post("/auth/google", {"idToken": google_token()})
        self.assertEqual(again.json()["status"], "signed_in")
        self.assertEqual(again.json()["user_id"], user.pk)

    def test_a_linked_account_signs_in_even_after_its_email_changed(self, _key):
        pilot = User.objects.get(email="pilot@example.com")
        UserProfile.objects.filter(user=pilot).update(google_sub="google-sub-1")
        resp = self.post("/auth/google", {"idToken": google_token(email="renamed@gmail.com")})
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["status"], "signed_in")
        self.assertEqual(resp.json()["user_id"], pilot.pk)

    def test_an_address_registered_with_a_password_needs_the_password_once(self, _key):
        token = google_token(email="pilot@example.com")
        resp = self.post("/auth/google", {"idToken": token})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "GOOGLE_LINK_REQUIRED")

        wrong = self.post("/auth/google/link", {"idToken": token, "password": "not-it"})
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(wrong.json()["code"], "invalid_credentials")

        linked = self.post("/auth/google/link", {"idToken": token, "password": "azeaze"})
        self.assertEqual(linked.status_code, 200, linked.content)
        pilot = User.objects.get(email="pilot@example.com")
        self.assertEqual(pilot.userprofile.google_sub, "google-sub-1")
        self.assertEqual(self.post("/auth/google", {"idToken": token}).json()["status"], "signed_in")

    def test_an_account_without_password_is_linked_directly(self, _key):
        pilot = User.objects.get(email="pilot@example.com")
        pilot.set_unusable_password()
        pilot.save()
        resp = self.post("/auth/google", {"idToken": google_token(email="pilot@example.com")})
        self.assertEqual(resp.json()["status"], "signed_in")
        pilot.userprofile.refresh_from_db()
        self.assertEqual(pilot.userprofile.google_sub, "google-sub-1")

    def test_a_google_account_links_to_one_cloudy_account_only(self, _key):
        other = User.objects.exclude(email="pilot@example.com").filter(userprofile__isnull=False).first()
        UserProfile.objects.filter(user=other).update(google_sub="google-sub-1")
        token = google_token(email="pilot@example.com")
        resp = self.post("/auth/google/link", {"idToken": token, "password": "azeaze"})
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["code"], "GOOGLE_ACCOUNT_IN_USE")

    def test_registration_refuses_a_taken_address_and_invalid_fields(self, _key):
        taken = self.post(
            "/auth/google/complete-registration",
            self.profile_body(idToken=google_token(email="pilot@example.com")),
        )
        self.assertEqual(taken.status_code, 409)
        self.assertEqual(taken.json()["code"], "EMAIL_TAKEN")

        invalid = self.post("/auth/google/complete-registration", self.profile_body(phoneNumber="call me"))
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("phone", invalid.json()["errors"])
        self.assertFalse(User.objects.filter(email="new.pilot@gmail.com").exists())

    def test_tokens_that_are_not_google_proof_are_refused(self, _key):
        refused = [
            google_token(key=OTHER_KEY),
            google_token(aud="someone-else.apps.googleusercontent.com"),
            google_token(iss="https://evil.example.com"),
            google_token(exp=int(time.time()) - 60),
            google_token(email_verified=False),
            google_token(email=None),
            "not-a-jwt",
        ]
        for token in refused:
            with self.subTest(token=token[:20]):
                resp = self.post("/auth/google", {"idToken": token})
                self.assertEqual(resp.status_code, 401, resp.content)
                self.assertEqual(resp.json()["code"], "GOOGLE_TOKEN_INVALID")

    @override_config(SIGNUP_AUTHORIZED=False)
    def test_closed_sign_up_still_lets_existing_pilots_in(self, _key):
        closed = self.post("/auth/google", {"idToken": google_token()})
        self.assertEqual(closed.status_code, 403)
        self.assertEqual(closed.json()["code"], "signup_closed")
        UserProfile.objects.filter(user__email="pilot@example.com").update(google_sub="google-sub-1")
        self.assertEqual(self.post("/auth/google", {"idToken": google_token()}).json()["status"], "signed_in")

    @override_settings(GOOGLE_OAUTH_CLIENT_IDS=[])
    def test_google_sign_in_is_off_without_a_client_id(self, _key):
        resp = self.post("/auth/google", {"idToken": google_token()})
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["code"], "GOOGLE_SIGN_IN_DISABLED")

    def test_google_keys_out_of_reach_is_not_a_bad_token(self, signing_key):
        signing_key.side_effect = jwt.PyJWKClientConnectionError("down")
        resp = self.post("/auth/google", {"idToken": google_token()})
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["code"], "GOOGLE_UNAVAILABLE")
