"""A product photo downloaded from Shopify is one file on disk and one File record,
not a second copy under a suffixed name that nothing points to.

Needs a site (it writes a real File and rolls back):
    bench --site <site> run-tests --module alaiy_os_connector_shopify.shopify.tests.test_media_saved_once
"""

import io
import os
import unittest
from unittest.mock import MagicMock, patch

import frappe
from PIL import Image

from alaiy_os_connector_shopify.shopify.product import media


class TestDownloadedPhotoSavedOnce(unittest.TestCase):
	def test_one_file_on_disk_per_downloaded_photo(self):
		buffer = io.BytesIO()
		Image.new("RGB", (24, 24), (9, 99, 199)).save(buffer, format="JPEG")
		stem = f"shopify-once-{frappe.generate_hash(length=8)}"
		folder = frappe.get_site_path("public", "files")
		self.addCleanup(lambda: [os.remove(os.path.join(folder, f)) for f in os.listdir(folder) if f.startswith(stem)])
		self.addCleanup(frappe.db.rollback)
		response = MagicMock(content=buffer.getvalue())

		with patch("requests.get", return_value=response):
			url = media._download_to_file(f"https://cdn.shopify.com/s/files/{stem}.jpg?v=1", "Item", "ITEM-X")

		self.assertEqual(sorted(f for f in os.listdir(folder) if f.startswith(stem)), [os.path.basename(url)])
		self.assertEqual(frappe.db.count("File", {"file_url": url, "attached_to_name": "ITEM-X"}), 1)


if __name__ == "__main__":
	unittest.main()
