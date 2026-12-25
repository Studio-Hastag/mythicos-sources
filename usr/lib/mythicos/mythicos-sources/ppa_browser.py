#!/usr/bin/python3
import gettext
import locale
import os
import sys

import gi
from gi.repository import GLib
GLib.set_prgname("mythicos-sources")

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gtk, Gio, Adw

import apt
import aptkit.client
import aptkit.enums

# i18n
APP = 'mythicos-sources'
LOCALE_DIR = "/usr/share/mythicos/locale"
locale.bindtextdomain(APP, LOCALE_DIR)
gettext.bindtextdomain(APP, LOCALE_DIR)
gettext.textdomain(APP)
_ = gettext.gettext


class PPA_Browser(Adw.Application):

    def __init__(self, base_codename, ppa_file, ppa_owner, ppa_name):
        super().__init__(application_id="fr.hastag.mythicos.sources.ppabrowser", flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.base_codename = base_codename
        self.ppa_file = ppa_file
        self.ppa_owner = ppa_owner
        self.ppa_name = ppa_name
        self.window = None

    def do_activate(self):
        if self.window is not None:
            self.window.present()
            return

        ppa_origin = "LP-PPA-%s-%s" % (self.ppa_owner, self.ppa_name)
        ppa_origin_simple = "LP-PPA-%s" % (self.ppa_owner)

        if not os.path.exists(self.ppa_file):
            print("%s not found!" % self.ppa_file)
            sys.exit(1)

        self.packages_to_install = []
        self.packages_installed_from_ppa = []

        ui_file = "/usr/lib/mythicos/mythicos-sources/mythicos-sources.ui"

        self.builder = Gtk.Builder()
        self.builder.set_translation_domain("mythicos-sources")
        self.builder.add_from_file(ui_file)

        self.window = self.builder.get_object("ppa_window")
        self.window.set_application(self)
        self.window.set_title(_("PPA"))
        self.window.set_icon_name("mythicos-sources")
        self.window.connect("close-request", lambda w: self.quit())
        self.builder.get_object("button_cancel").connect("clicked", lambda b: self.quit())

        self.install_button = self.builder.get_object("button_install")
        self.install_button.connect("clicked", self.install)
        self.install_button.set_sensitive(False)
        self.builder.get_object("label_ppa_name").set_markup("%s/%s" % (self.ppa_owner, self.ppa_name))

        self.model = Gtk.ListStore(object, bool, str)
        treeview = self.builder.get_object("treeview_ppa_pkgs")
        treeview.set_model(self.model)
        self.model.set_sort_column_id(2, Gtk.SortType.ASCENDING)

        r = Gtk.CellRendererToggle()
        r.connect("toggled", self.toggled)
        col = Gtk.TreeViewColumn("", r)
        col.set_cell_data_func(r, self.datafunction_checkbox)
        treeview.append_column(col)
        col.set_sort_column_id(1)

        r = Gtk.CellRendererText()
        col = Gtk.TreeViewColumn("", r, markup=2)
        treeview.append_column(col)
        col.set_sort_column_id(2)

        cache = apt.Cache()
        with open(self.ppa_file, encoding="utf-8", errors="replace") as f:
            packages = sorted({line.split(":", 1)[1].strip() for line in f if line.startswith("Package:")})
        for package in packages:
            if package in cache:
                pkg = cache[package]
                candidate = pkg.candidate
                if candidate is not None and candidate.downloadable:
                    for origin in candidate.origins:
                        if origin.origin == ppa_origin or origin.origin == ppa_origin_simple:
                            if pkg.is_installed:
                                if pkg.installed.version != candidate.version:
                                    already_installed_str = _("version %s already installed") % pkg.installed.version
                                    self.model.append((pkg, False, "<b>%s</b>\n%s (%s)" % (pkg.name, candidate.version, already_installed_str)))
                                else:
                                    already_installed_str = _("already installed")
                                    self.model.append((pkg, False, "<b>%s</b>\n%s (%s)" % (pkg.name, candidate.version, already_installed_str)))
                                    self.packages_installed_from_ppa.append(pkg.name)
                            else:
                                self.model.append((pkg, False, "<b>%s</b>\n%s" % (pkg.name, candidate.version)))
                            break

        self.window.present()

    def datafunction_checkbox(self, column, cell, model, iter_, data):
        pkg_name = model.get_value(iter_, 0).name
        if pkg_name in self.packages_installed_from_ppa:
            cell.set_property("activatable", False)
            cell.set_property("active", True)
        else:
            cell.set_property("activatable", True)
            cell.set_property("active", pkg_name in self.packages_to_install)

    def toggled(self, renderer, path):
        iter_ = self.model.get_iter(path)
        if iter_ is not None:
            pkg = self.model.get_value(iter_, 0)
            if pkg.name in self.packages_to_install:
                self.packages_to_install.remove(pkg.name)
            else:
                self.packages_to_install.append(pkg.name)

        self.install_button.set_sensitive(len(self.packages_to_install) > 0)

    def install(self, button):
        self.window.set_sensitive(False)

        self.progress_dialog = Adw.AlertDialog(heading=_("Installing packages..."))
        self.progress_bar = Gtk.ProgressBar(show_text=True)
        self.progress_bar.set_size_request(340, -1)
        self.progress_dialog.set_extra_child(self.progress_bar)
        self.progress_dialog.present(self.window)

        try:
            client = aptkit.client.AptClient()
            transaction = client.install_packages(self.packages_to_install)
            transaction.connect("progress-changed", self.on_progress)
            transaction.connect("status-details-changed", self.on_status_details)
            transaction.connect("error", self.on_error)
            transaction.connect("finished", self.on_finished)
            transaction.run()
        except Exception as error:
            # e.g. the authentication dialog was dismissed
            print(error, file=sys.stderr)
            self.progress_dialog.force_close()
            self.window.set_sensitive(True)

    def on_progress(self, transaction, progress):
        self.progress_bar.set_fraction(progress / 100.0)

    def on_status_details(self, transaction, details):
        if details:
            self.progress_bar.set_text(details)

    def on_error(self, transaction, error_code, error_details):
        self.progress_dialog.force_close()
        err = Adw.AlertDialog(heading=_("Error"), body=error_details)
        err.add_response("ok", _("OK"))
        err.set_default_response("ok")
        err.set_close_response("ok")
        err.choose(self.window, None, lambda d, r: self.quit())

    def on_finished(self, transaction, exit_state):
        if exit_state == aptkit.enums.EXIT_CANCELLED:
            self.progress_dialog.force_close()
            self.window.set_sensitive(True)
        elif exit_state != aptkit.enums.EXIT_FAILED:
            self.progress_dialog.force_close()
            self.quit()


if __name__ == "__main__":
    base_codename = sys.argv[1]
    ppa_file = sys.argv[2]
    ppa_owner = sys.argv[3]
    ppa_name = sys.argv[4]
    app = PPA_Browser(base_codename, ppa_file, ppa_owner, ppa_name)
    app.run(None)
