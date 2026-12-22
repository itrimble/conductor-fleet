"""The color mark stays drawable by the icon tool, and the menu glyph is a template."""
import importlib.util
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

from conductor_fleet import mac

ROOT = Path(__file__).resolve().parents[1]
SVG = "{http://www.w3.org/2000/svg}"


def icon_tool():
    spec = importlib.util.spec_from_file_location("conductor_icons", ROOT / "tools" / "icons.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Mark(unittest.TestCase):
    def test_both_copies_are_plain_polygons(self):
        web = (ROOT / "conductor_fleet/web/mark.svg").read_bytes()
        self.assertEqual(web, (ROOT / "assets/mark.svg").read_bytes())
        paths = ElementTree.fromstring(web).findall(SVG + "path")
        self.assertGreaterEqual(len(paths), 8)
        for path in paths:
            drawing = path.attrib["d"]
            self.assertRegex(drawing, r"^[MLZmlz0-9 ]+$")
            numbers = [int(item) for item in re.findall(r"\d+", drawing)]
            self.assertEqual(len(numbers) % 2, 0)
            self.assertGreaterEqual(len(numbers), 6)
            self.assertTrue(all(0 <= number <= 63 for number in numbers))

    def test_menu_icon_is_a_black_template(self):
        try:
            from PIL import Image, ImageChops
        except ImportError:
            self.skipTest("Pillow is installed with the icon tool, not the app")
        path = ROOT / "conductor_fleet/web/menubar.png"
        stored = Image.open(path)
        drawn = icon_tool().menu_icon()
        self.assertIsNone(ImageChops.difference(stored, drawn).getbbox())
        self.assertEqual(stored.size, (36, 36))
        self.assertEqual(stored.mode, "RGBA")
        pixels = [stored.getpixel((x, y)) for y in range(stored.height) for x in range(stored.width)]
        self.assertTrue(any(pixel[3] == 0 for pixel in pixels))
        self.assertTrue(any(pixel[3] == 255 for pixel in pixels))
        self.assertTrue(all(pixel[:3] == (0, 0, 0) for pixel in pixels if pixel[3]))

    def test_packages_carry_the_menu_icon(self):
        for name in ("tools/Conductor.spec", "tools/portable.py", "conductor_fleet/cli.py"):
            self.assertIn("menubar.png", (ROOT / name).read_text())

    def test_status_item_uses_a_template_and_a_menu(self):
        class Menu:
            def __init__(self):
                self.entries = []

            def addItemWithTitle_action_keyEquivalent_(self, title, action, key):
                entry = SimpleNamespace(title=title, action=action, key=key, target=None)

                def set_target(target, item=entry):
                    item.target = target

                entry.setTarget_ = set_target
                self.entries.append(entry)
                return entry

            def addItem_(self, entry):
                self.entries.append(entry)

        class Button:
            def setImage_(self, image):
                self.image = image

            def setToolTip_(self, text):
                self.tip = text

            def setAccessibilityLabel_(self, text):
                self.label = text

        class Image:
            def setSize_(self, size):
                self.size = size

            def setTemplate_(self, flag):
                self.template = flag

        class Item:
            def __init__(self):
                self.control = Button()

            def button(self):
                return self.control

            def setMenu_(self, menu):
                self.menu = menu

        class Kit:
            NSSquareStatusItemLength = -2
            item = Item()
            menu = Menu()

            @staticmethod
            def NSMakeSize(width, height):
                return (width, height)

            class NSImage:
                @staticmethod
                def alloc():
                    return Kit.NSImage

                @staticmethod
                def initWithContentsOfFile_(path):
                    Kit.loaded = path
                    return Image()

            class NSStatusBar:
                @staticmethod
                def systemStatusBar():
                    return Kit.NSStatusBar

                @staticmethod
                def statusItemWithLength_(length):
                    Kit.length = length
                    return Kit.item

            class NSMenu:
                @staticmethod
                def alloc():
                    return Kit.NSMenu

                @staticmethod
                def init():
                    return Kit.menu

            class NSMenuItem:
                @staticmethod
                def separatorItem():
                    return "separator"

        delegate = SimpleNamespace()
        item = mac.menu_status(Kit, delegate)
        self.assertIs(item, Kit.item)
        self.assertTrue(Kit.loaded.endswith("menubar.png"))
        self.assertEqual(Kit.length, -2)
        self.assertEqual(item.control.image.size, (18, 18))
        self.assertTrue(item.control.image.template)
        self.assertEqual(item.control.tip, "Conductor")
        self.assertEqual(item.control.label, "Conductor")
        shown = [entry.title for entry in Kit.menu.entries if isinstance(entry, SimpleNamespace)]
        self.assertEqual(shown, ["Show Conductor", "Quit Conductor"])
        self.assertIs(Kit.menu.entries[0].target, delegate)
        self.assertEqual(Kit.menu.entries[0].action, "showConductor:")
        self.assertEqual(Kit.menu.entries[2].action, "terminate:")
        self.assertIn("separator", Kit.menu.entries)
