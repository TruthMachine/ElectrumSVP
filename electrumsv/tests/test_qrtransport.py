import unittest

from electrumsv import qrtransport as qr


class TestQRChunkSize(unittest.TestCase):
    def test_wire_compatible_splits(self):
        # Frame count and first chunk length from the original uniform splitter.
        cases = (
            ("abc", None, 1, 3),
            ("a" * 8000, None, 10, 816),
            ("é" * 4500, None, 12, 407),
            ("🚀" * 20900, None, 103, 203),
            ("a" * 1600 + "🚀" * 390, 850, 9, 224),
            ("é|🎄abc" * 900, 97, 56, 97),
        )
        for text, cap, count, width in cases:
            with self.subTest(length=len(text), cap=cap):
                frames = qr.create_frames(text, cap, "über")
                self.assertEqual(len(frames), count)
                self.assertEqual(len(qr.parse_frame(frames[0])["payload"]), width)
                receiver = qr.QRReassembler()
                for frame in reversed(frames):
                    self.assertLessEqual(len(frame.encode("utf-8")), qr.MAX_FRAME_BYTES)
                    receiver.add_frame(frame)
                self.assertEqual(receiver.reassemble(), text)
