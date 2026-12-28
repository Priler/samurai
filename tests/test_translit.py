import unittest

from services.translit import to_cyrillic


class TranslitTests(unittest.TestCase):
    def test_reported_message(self):
        self.assertEqual(
            to_cyrillic('yeshyo besit,\n"mol etu fignyu ya toje mogu s ai",\n'
                        "ili pitayutsa sporit shto coding uje umer."),
            'ещё бесит,\n"мол эту фигню я тоже могу с ai",\nили пытаются спорить что coding уже умер.',
        )

    def test_common_phrases(self):
        for source, expected in {
            "Privet, kak dela?": "Привет, как дела?",
            "4to ti delaesh": "что ты делаешь",
            "on hochet kupit noviy telefon": "он хочет купить новый телефон",
            "PRIVET vsem, ya iz moskvy": "ПРИВЕТ всем, я из москвы",
            "shyol dojd i ona yego zhdala": "шёл дождь и она его ждала",
        }.items():
            self.assertEqual(to_cyrillic(source), expected)

    def test_links_mentions_numbers_and_cyrillic_are_kept(self):
        for text in ("https://t.me/privet", "@vasya_pupkin #novosti /start", "example.com/kak", "уже по-русски",
                     "16gb 44", "chatgpt api"):
            self.assertEqual(to_cyrillic(text), text)


if __name__ == "__main__":
    unittest.main()
