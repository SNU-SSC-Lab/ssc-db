"""The signed address of a file (ssc_db/file_link.py). deploy/test-files.sh checks that nginx takes it."""
import unittest

from ssc_db.file_link import signed_path

KEY = "0123456789abcdef" * 4
SLIDES = "b3cc0475bb78a5026098858e9889acf666d31062d513d303314eca31d36e72f2"


class SignedPathTest(unittest.TestCase):
    def test_the_example_of_the_spec(self):                                                    # 41
        # SPEC-0004 has the same example, made with openssl, so that the site can check itself with it.
        self.assertEqual(
            signed_path(KEY, SLIDES, name="3주차 발표 (1).pdf", media_type="application/pdf", expires=1800000000),
            f"/files/{SLIDES}?name=3%EC%A3%BC%EC%B0%A8%20%EB%B0%9C%ED%91%9C%20%281%29.pdf&type=application/pdf"
            "&expires=1800000000&signature=3_E_I7qxDTrqTn2nN2WCpQ")

    def test_a_name_cannot_change_the_address(self):                                           # 41
        path = signed_path(KEY, SLIDES, name="a&type=text/html \"';\r\n*%", media_type="application/pdf", expires=1)
        self.assertTrue(path.startswith(
            f"/files/{SLIDES}?name=a%26type%3Dtext%2Fhtml%20%22%27%3B%0D%0A%2A%25&type=application/pdf&"), path)


if __name__ == "__main__":
    unittest.main()
