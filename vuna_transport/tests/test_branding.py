from __future__ import annotations

import os
from io import BytesIO
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from PIL import Image

from vuna_transport.branding import (
	APP_NAME,
	CACHE_KEY,
	LOGO_FIELD,
	SETTINGS_DOCTYPE,
	TITLE_FIELD,
	apply_branding_to_boot,
	get_app_branding,
	get_default_branding,
)


def _make_image_bytes(
	fmt: str = "PNG",
	size: tuple[int, int] = (64, 64),
	color: tuple[int, int, int] = (34, 139, 34),
) -> bytes:
	buf = BytesIO()
	img = Image.new("RGBA" if fmt == "PNG" else "RGB", size, color)
	img.save(buf, format=fmt)
	return buf.getvalue()


def _attach_public_file(
	filename: str,
	content: bytes,
	*,
	is_private: int = 0,
	attached_to_doctype: str | None = SETTINGS_DOCTYPE,
	attached_to_name: str | None = SETTINGS_DOCTYPE,
	attached_to_field: str | None = LOGO_FIELD,
):
	return frappe.get_doc(
		{
			"doctype": "File",
			"file_name": filename,
			"is_private": is_private,
			"attached_to_doctype": attached_to_doctype,
			"attached_to_name": attached_to_name,
			"attached_to_field": attached_to_field,
			"content": content,
		}
	).insert(ignore_permissions=True)


def _make_user(email: str, roles: list[str]):
	if frappe.db.exists("User", email):
		user = frappe.get_doc("User", email)
		user.roles = []
		for role in roles:
			user.append("roles", {"role": role})
		user.save(ignore_permissions=True)
		return user
	return frappe.get_doc(
		{
			"doctype": "User",
			"email": email,
			"first_name": "Test",
			"last_name": "Transport",
			"enabled": 1,
			"send_welcome_email": 0,
			"roles": [{"role": role} for role in roles],
		}
	).insert(ignore_permissions=True)


class TestVunaTransportBranding(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		doc = frappe.get_single(SETTINGS_DOCTYPE)
		if not doc.get("demand_sources"):
			doc.append("demand_sources", {"source_document_type": "Sales Order", "creation_mode": "Manual"})
		doc.set(TITLE_FIELD, "")
		doc.set(LOGO_FIELD, "")
		doc.save(ignore_permissions=True)
		frappe.cache.delete_value(CACHE_KEY)

	def test_b01_b02_defaults_and_independent_override_clear(self):
		default_title, default_logo = get_default_branding()
		self.assertEqual(
			get_app_branding(), {"app_name": APP_NAME, "title": default_title, "logo": default_logo}
		)

		file_doc = _attach_public_file("transport-brand.png", _make_image_bytes("PNG", color=(11, 22, 33)))
		doc = frappe.get_single(SETTINGS_DOCTYPE)
		doc.set(TITLE_FIELD, "FleetX")
		doc.set(LOGO_FIELD, file_doc.file_url)
		doc.save()

		b = get_app_branding()
		self.assertEqual(b["title"], "FleetX")
		self.assertTrue(b["logo"].startswith(f"{file_doc.file_url}?v="))

		doc.set(TITLE_FIELD, "")
		doc.save()
		b = get_app_branding()
		self.assertEqual(b["title"], default_title)
		self.assertTrue(b["logo"].startswith(f"{file_doc.file_url}?v="))

	def test_b03_b19_transport_manager_operational_save_allowed_branding_blocked(self):
		_make_user("transport_mgr_branding@example.com", ["Transport Manager"])
		_make_user("sys_mgr_transport@example.com", ["System Manager"])

		frappe.set_user("sys_mgr_transport@example.com")
		doc = frappe.get_single(SETTINGS_DOCTYPE)
		doc.set(TITLE_FIELD, "Logistics Hub")
		doc.save()
		self.assertEqual(get_app_branding()["title"], "Logistics Hub")

		frappe.set_user("transport_mgr_branding@example.com")
		doc = frappe.get_single(SETTINGS_DOCTYPE)
		doc.load_suggestion_option_count = 4 if doc.load_suggestion_option_count != 4 else 5
		doc.save()
		self.assertEqual(get_app_branding()["title"], "Logistics Hub")

		doc.set(TITLE_FIELD, "Hijacked")
		doc.save()
		self.assertEqual(get_app_branding()["title"], "Logistics Hub")
		self.assertEqual(
			frappe.db.get_single_value(SETTINGS_DOCTYPE, TITLE_FIELD, cache=False),
			"Logistics Hub",
		)

		doc.flags.ignore_permlevel_for_fields = [TITLE_FIELD]
		doc.set(TITLE_FIELD, "Hijacked")
		with self.assertRaises(frappe.PermissionError):
			doc.save()

	def test_b04_b05_b07_validation_fallback_and_secret_non_leakage(self):
		_default_title, default_logo = get_default_branding()
		doc = frappe.get_single(SETTINGS_DOCTYPE)
		doc.google_maps_android_api_key = "secret-android-key"
		doc.save()

		branding = get_app_branding()
		self.assertEqual(set(branding.keys()), {"app_name", "title", "logo"})
		self.assertNotIn("secret-android-key", str(branding))

		priv = _attach_public_file("tr-priv.png", _make_image_bytes("PNG", color=(44, 55, 66)), is_private=1)
		bad_doc = frappe.get_single(SETTINGS_DOCTYPE)
		bad_doc.set(LOGO_FIELD, priv.file_url)
		with self.assertRaises(frappe.ValidationError):
			bad_doc.save()

		svg = _attach_public_file("tr-spoof.png", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
		bad_doc = frappe.get_single(SETTINGS_DOCTYPE)
		bad_doc.set(LOGO_FIELD, svg.file_url)
		with self.assertRaises(frappe.ValidationError):
			bad_doc.save()

		temp = _attach_public_file("tr-temp.webp", _make_image_bytes("WEBP", color=(77, 88, 99)))
		ok_doc = frappe.get_single(SETTINGS_DOCTYPE)
		ok_doc.set(TITLE_FIELD, "Fleet Live")
		ok_doc.set(LOGO_FIELD, temp.file_url)
		ok_doc.save()
		self.assertTrue(get_app_branding()["logo"].startswith(temp.file_url))

		disk_path = frappe.get_site_path("public", "files", os.path.basename(temp.file_url))
		os.remove(disk_path)
		fallback = get_app_branding()
		self.assertEqual(fallback["title"], "Fleet Live")
		self.assertEqual(fallback["logo"], default_logo)

	def test_b08_desktop_icons_child_parent_icon_preserved(self):
		file_doc = _attach_public_file("transport-icon.png", _make_image_bytes("PNG", color=(120, 130, 140)))
		doc = frappe.get_single(SETTINGS_DOCTYPE)
		doc.set(TITLE_FIELD, "My Fleet")
		doc.set(LOGO_FIELD, file_doc.file_url)
		doc.save()

		bootinfo = frappe._dict(
			app_data=[
				{
					"app_name": APP_NAME,
					"app_title": "Vuna Transport",
					"app_logo_url": "/assets/vuna_transport/images/vuna_transport.png",
					"app_route": "/desk/vuna_transport",
					"on_apps_screen": True,
					"dock": [],
				}
			],
			desktop_icons=[
				{
					"name": "Vuna Transport",
					"label": "Vuna Transport",
					"icon_type": "App",
					"app": APP_NAME,
					"standard": 1,
					"logo_url": "/assets/vuna_transport/images/vuna_transport.png",
				},
				{
					"name": "Dispatch Operations",
					"label": "Dispatch Operations",
					"icon_type": "Link",
					"app": APP_NAME,
					"parent_icon": "Vuna Transport",
					"standard": 1,
				},
			],
		)
		with patch("frappe.get_installed_apps", return_value=["frappe", "erpnext", APP_NAME]):
			apply_branding_to_boot(bootinfo)

		self.assertEqual(bootinfo.app_data[0]["app_title"], "My Fleet")
		self.assertEqual(bootinfo.desktop_icons[0]["label"], "My Fleet")
		self.assertEqual(bootinfo.desktop_icons[1]["label"], "Dispatch Operations")
		self.assertEqual(bootinfo.desktop_icons[1]["parent_icon"], "My Fleet")

	def test_b09_coinstalled_apps_not_overwritten(self):
		default_title, default_logo = get_default_branding()
		tr_doc = frappe.get_single(SETTINGS_DOCTYPE)
		tr_doc.set(TITLE_FIELD, "TruckOps")
		tr_doc.save()

		sibling_entry = {
			"app_name": "vunapos",
			"app_title": "ShopPOS",
			"app_logo_url": "/files/shop-pos.png?v=12345678",
			"app_route": "/vunapos",
			"desk_route": "/desk/vunapos/pos-profile",
			"on_apps_screen": True,
			"dock": [],
		}
		sibling_icon = {
			"name": "VunaPOS",
			"label": "ShopPOS",
			"icon_type": "App",
			"app": "vunapos",
			"standard": 1,
			"logo_url": "/files/shop-pos.png?v=12345678",
		}
		bootinfo = frappe._dict(
			app_data=[
				dict(sibling_entry),
				{
					"app_name": APP_NAME,
					"app_title": default_title,
					"app_logo_url": default_logo,
					"app_route": "/desk/vuna_transport",
					"on_apps_screen": True,
					"dock": [],
				},
			],
			desktop_icons=[
				dict(sibling_icon),
				{
					"name": "Vuna Transport",
					"label": default_title,
					"icon_type": "App",
					"app": APP_NAME,
					"standard": 1,
					"logo_url": default_logo,
				},
			],
		)
		with patch("frappe.get_installed_apps", return_value=["frappe", "erpnext", "vunapos", APP_NAME]):
			apply_branding_to_boot(bootinfo)

		self.assertEqual(bootinfo.app_data[0], sibling_entry)
		self.assertEqual(bootinfo.desktop_icons[0], sibling_icon)
		self.assertEqual(bootinfo.app_data[1]["app_title"], "TruckOps")
		self.assertEqual(bootinfo.desktop_icons[1]["label"], "TruckOps")

		tr_doc.set(TITLE_FIELD, "")
		tr_doc.save()
		with patch("frappe.get_installed_apps", return_value=["frappe", "erpnext", "vunapos", APP_NAME]):
			apply_branding_to_boot(bootinfo)

		self.assertEqual(bootinfo.app_data[0], sibling_entry)
		self.assertEqual(bootinfo.desktop_icons[0], sibling_icon)
		self.assertEqual(bootinfo.app_data[1]["app_title"], default_title)
		self.assertEqual(bootinfo.desktop_icons[1]["label"], default_title)
