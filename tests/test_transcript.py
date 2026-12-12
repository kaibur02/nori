import unittest

from home_config import use_config
from nori.transcript import correct


class TranscriptFixTest(unittest.TestCase):
    def test_greeting_with_a_misheard_name_becomes_the_name(self):
        # Heard for "Hi Nori" at the 2026-11-26 desk check.
        for heard in ("Hry", "Hi Lurie", "H Norage", "Hi Lie", "Hello Laurie.", "hi norm"):
            with self.subTest(heard=heard):
                fixed = correct(heard)
                self.assertTrue(fixed.endswith("Nori"), fixed)
                self.assertTrue(fixed.startswith(("Hi", "Hello")), fixed)

    def test_ordinary_greetings_and_requests_are_left_alone(self):
        for text in ("Hi Nori", "Hi, Nori.", "Hi there", "Hello world", "Hello", "Hey everyone",
                     "create a note saying blue chair", "No I stop talking", "I don't worry",
                     "the cabin has a berth", "I was born in Birth"):
            with self.subTest(text=text):
                self.assertEqual(correct(text), text)

    def test_name_spelling_variants_are_repaired_anywhere(self):
        self.assertEqual(correct("Norie, open the browser"), "Nori, open the browser")
        self.assertEqual(correct("thanks Norry"), "thanks Nori")

    def test_home_place_is_repaired_only_where_a_place_belongs(self):
        use_config(self)
        self.assertEqual(correct("Nori, what's the weather like in berth today?"),
                         "Nori, what's the weather like in Perth today?")
        self.assertEqual(correct("weather for purth tomorrow"), "weather for Perth tomorrow")
        self.assertEqual(correct("berth weather"), "Perth weather")
        self.assertEqual(correct("what's the weather in birth today"), "what's the weather in Perth today")
        self.assertEqual(correct("book a berth on the ship"), "book a berth on the ship")

    def test_no_place_is_repaired_without_a_configured_home(self):
        use_config(self, '')
        self.assertEqual(correct("what's the weather in berth today"), "what's the weather in berth today")
        self.assertEqual(correct("Hi Lurie"), "Hi Nori")

    def test_a_home_without_known_mishearings_is_left_alone(self):
        use_config(self, 'home_place = "Lisbon"\n')
        self.assertEqual(correct("weather for purth tomorrow"), "weather for purth tomorrow")


if __name__ == "__main__":
    unittest.main()
