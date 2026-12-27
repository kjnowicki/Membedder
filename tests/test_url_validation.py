import unittest

from main import get_url_platform
from sites.reddit import _is_direct_image_url


class TestUrlPlatformClassification(unittest.TestCase):
    def test_supported_platforms(self):
        cases = [
            ("https://instagram.com/p/abc123/", "instagram"),
            ("https://www.instagram.com/reel/abc123/", "instagram"),
            ("https://m.instagram.com/p/abc123/", "instagram"),
            ("https://x.com/user/status/123", "x"),
            ("https://www.x.com/user/status/123", "x"),
            ("https://m.x.com/user/status/123", "x"),
            ("https://twitter.com/user/status/123", "x"),
            ("https://www.twitter.com/user/status/123", "x"),
            ("https://m.twitter.com/user/status/123", "x"),
            ("https://reddit.com/r/aww/comments/123/test/", "reddit"),
            ("https://www.reddit.com/r/aww/comments/123/test/", "reddit"),
            ("https://m.reddit.com/r/aww/comments/123/test/", "reddit"),
            ("https://old.reddit.com/r/aww/comments/123/test/", "reddit"),
            ("https://v.redd.it/abc123", "reddit"),
            ("https://facebook.com/watch/?v=123", "facebook"),
            ("https://www.facebook.com/reel/123", "facebook"),
            ("https://m.facebook.com/story.php?id=123", "facebook"),
            ("https://fb.watch/abc123/", "facebook"),
            ("https://www.fb.watch/abc123/", "facebook"),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(get_url_platform(url), expected)

    def test_rejects_spoofed_or_substring_hosts(self):
        spoofed = [
            "https://evil.com/instagram.com/p/123",
            "https://notinstagram.com/p/123",
            "https://instagram.com.evil.com/p/123",
            "https://instagram.com@evil.com/p/123",
            "https://evil.com/?next=https://x.com/user/status/1",
            "https://myx.com/user/status/1",
            "https://reddit.com.attacker.org/r/aww/comments/1/x/",
            "https://facebook.com.evil.net/video",
            "javascript://instagram.com/%0aalert(1)",
            "ftp://instagram.com/p/123",
        ]
        for url in spoofed:
            with self.subTest(url=url):
                self.assertIsNone(get_url_platform(url))

    def test_query_containing_other_domain_uses_actual_host(self):
        self.assertEqual(
            get_url_platform("https://x.com/user/status/123?ref=https://instagram.com/p/abc"),
            "x",
        )


class TestRedditDirectImageUrl(unittest.TestCase):
    def test_valid_direct_images(self):
        valid = [
            "https://i.redd.it/abc123",
            "https://i.redd.it/abc123.jpg",
            "https://i.imgur.com/abc123",
            "https://i.imgur.com/abc123.png",
            "https://example.com/path/photo.JPEG",
            "https://example.com/path/anim.gif?foo=bar",
            "http://example.com/pic.webp",
        ]
        for url in valid:
            with self.subTest(url=url):
                self.assertTrue(_is_direct_image_url(url))

    def test_rejects_spoofed_image_hosts(self):
        invalid = [
            "",
            "https://i.redd.it.evil.com/abc123",
            "https://evil-i.redd.it/abc123",
            "https://i.imgur.com.attacker.org/abc123",
            "https://i.imgur.com@evil.com/abc123",
            "https://example.com/not-an-image",
            "ftp://i.redd.it/abc123.jpg",
        ]
        for url in invalid:
            with self.subTest(url=url):
                self.assertFalse(_is_direct_image_url(url))


if __name__ == "__main__":
    unittest.main()
