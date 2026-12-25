#!/usr/bin/python3
import gettext
import os
import subprocess
import sys
import threading
import locale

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

(PKG_ID, PKG_CHECKED, PKG_NAME, PKG_INSTALLED_VERSION, PKG_REPO_VERSION, PKG_SORT_NAME) = range(6)

# Used as a decorator to run things in the background
def run_async(func):
    def wrapper(*args, **kwargs):
        thread = threading.Thread(target=func, args=args, kwargs=kwargs)
        thread.daemon = True
        thread.start()
        return thread
    return wrapper

# Used as a decorator to run things in the main loop, from another thread
def idle(func):
    def wrapper(*args):
        GLib.idle_add(func, *args)
    return wrapper

# Returns a tuple containing two lists
# The first list is a list of orphaned packages (packages which have no origin)
# The second list is a list of packages which version is not the official version (this does not
# include packages which simply aren't up to date)
def get_foreign_packages(find_orphans=True, find_downgradable_packages=True):
    orphan_packages = []
    downgradable_packages = []

    cache = apt.Cache()

    # python-apt doesn't give us a constant for this value
    # it's "required" in English, but it could be anything in
    # other languages
    required_priority = cache['dpkg'].installed.priority

    for key in cache.keys():
        pkg = cache[key]
        if (pkg.is_installed):
            installed_version = pkg.installed.version

            # Find packages which aren't downloadable
            if (pkg.candidate is None) or (not pkg.candidate.downloadable):
                if find_orphans:
                    downloadable = False
                    for version in pkg.versions:
                        if version.downloadable:
                            downloadable = True
                    if not downloadable:
                        orphan_packages.append([pkg, installed_version])
            if pkg.candidate is not None:
                if find_downgradable_packages:
                    best_version = None
                    archive = None
                    for version in pkg.versions:
                        if not version.downloadable:
                            continue
                        for origin in version.origins:
                            if origin.origin is not None and origin.origin in ("Ubuntu", "Canonical", "Debian", "LinuxMint", "MythicOS"):
                                if best_version is None:
                                    best_version = version
                                    archive = origin.archive
                                else:
                                    if version.policy_priority > best_version.policy_priority:
                                        best_version = version
                                        archive = origin.archive
                                    elif version.policy_priority == best_version.policy_priority:
                                        # same priorities, compare version
                                        return_code = subprocess.call(["dpkg", "--compare-versions", version.version, "gt", best_version.version])
                                        if return_code == 0:
                                            best_version = version
                                            archive = origin.archive

                    if best_version is not None and installed_version != best_version and pkg.candidate.version != best_version.version:
                        downgradable_packages.append([pkg, installed_version, best_version, archive])

    return (orphan_packages, downgradable_packages)

class Foreign_Browser(Adw.Application):

    def __init__(self, mode):
        super().__init__(application_id="fr.hastag.mythicos.sources.foreign", flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.downgrade_mode = (mode == "downgrade")
        self.transaction_running = False
        self.window = None

    def do_activate(self):
        if self.window is not None:
            self.window.present()
            return

        ui_file = "/usr/lib/mythicos/mythicos-sources/mythicos-sources.ui"

        self.builder = Gtk.Builder()
        self.builder.set_translation_domain("mythicos-sources")
        self.builder.add_from_file(ui_file)

        self.window = self.builder.get_object("foreign_window")
        self.window.set_application(self)
        self.window.set_title(_("Foreign packages"))
        self.window.set_icon_name("mythicos-sources")
        self.window.connect("close-request", lambda w: self.quit())
        self.builder.get_object("button_foreign_cancel").connect("clicked", lambda b: self.quit())
        self.action_button = self.builder.get_object("button_foreign_action")
        self.action_button.connect("clicked", self.install)
        if self.downgrade_mode:
            self.action_button.set_label(_("Downgrade"))
            self.builder.get_object("label_foreign_explanation").set_markup("%s" % _("The version of the following packages doesn't match the one from the repositories:"))
        else:
            self.action_button.set_label(_("Remove"))
            self.builder.get_object("label_foreign_explanation").set_markup("%s" % _("The packages below are installed on your computer but not present in the repositories:"))
        self.action_button.set_sensitive(False)

        self.select_button = self.builder.get_object("button_foreign_select")
        self.select_button.connect("clicked", self.select_all)
        self.select_button.set_label(_("Select All"))
        self.select_button_selects_all = True

        self.model = Gtk.ListStore(str, bool, str, str, str, str)
        # PKG_ID, PKG_CHECKED, PKG_NAME, PKG_INSTALLED_VERSION, PKG_REPO_VERSION, PKG_SORT_NAME

        treeview = self.builder.get_object("treeview_foreign_pkgs")
        treeview.set_model(self.model)
        self.model.set_sort_column_id(PKG_SORT_NAME, Gtk.SortType.ASCENDING)

        cr = Gtk.CellRendererToggle()
        cr.connect("toggled", self.toggled)
        col = Gtk.TreeViewColumn("", cr)
        col.set_cell_data_func(cr, self.datafunction_checkbox)
        treeview.append_column(col)
        col.set_sort_column_id(PKG_CHECKED)

        r = Gtk.CellRendererText()
        col = Gtk.TreeViewColumn(_("Package"), r, markup = PKG_NAME)
        treeview.append_column(col)
        col.set_sort_column_id(PKG_NAME)

        r = Gtk.CellRendererText()
        col = Gtk.TreeViewColumn(_("Installed version"), r, markup = PKG_INSTALLED_VERSION)
        treeview.append_column(col)
        col.set_sort_column_id(PKG_INSTALLED_VERSION)

        if self.downgrade_mode:
            r = Gtk.CellRendererText()
            col = Gtk.TreeViewColumn(_("Repository version"), r, markup = PKG_REPO_VERSION)
            treeview.append_column(col)
            col.set_sort_column_id(PKG_REPO_VERSION)

        self.builder.get_object("stack1").set_visible_child_name("spin_page")
        self.builder.get_object("spinner").set_size_request(32, 32)
        self.builder.get_object("spinner").start()
        self.load_foreign_packages()

        treeview.connect("row-activated", self.treeview_row_activated)
        self.window.present()

    @run_async
    def load_foreign_packages(self):
        if self.downgrade_mode:
            (orphans, foreigns) = get_foreign_packages(find_orphans=False, find_downgradable_packages=True)
        else:
            (orphans, foreigns) = get_foreign_packages(find_orphans=True, find_downgradable_packages=False)
        self.update_ui(orphans, foreigns)

    @idle
    def update_ui(self, orphans, foreigns):
        self.model.clear()
        if self.downgrade_mode:
            # downgrade mode
            # Find packages which candidate isn't available
            for foreign in foreigns:
                (pkg, installed_version, best_version, archive) = foreign
                iter = self.model.insert_before(None, None)
                self.model.set_value(iter, PKG_ID, "%s=%s" % (pkg.name, best_version.version))
                self.model.set_value(iter, PKG_CHECKED, False)
                self.model.set_value(iter, PKG_NAME, "<b>%s</b>" % pkg.name)
                self.model.set_value(iter, PKG_INSTALLED_VERSION, installed_version)
                self.model.set_value(iter, PKG_REPO_VERSION, "%s (%s)" % (best_version.version, archive))
                self.model.set_value(iter, PKG_SORT_NAME, "%s %s" % (best_version.source_name, pkg.name))
        else:
            # remove mode
            # Find packages which aren't downloadable
            for orphan in orphans:
                (pkg, installed_version) = orphan
                iter = self.model.insert_before(None, None)
                self.model.set_value(iter, PKG_ID, "%s" % (pkg.name))
                self.model.set_value(iter, PKG_CHECKED, False)
                self.model.set_value(iter, PKG_NAME, "<b>%s</b>" % pkg.name)
                self.model.set_value(iter, PKG_INSTALLED_VERSION, installed_version)
                self.model.set_value(iter, PKG_REPO_VERSION, "")
                self.model.set_value(iter, PKG_SORT_NAME, "%s" % (pkg.name))

        self.builder.get_object("spinner").stop()
        self.builder.get_object("stack1").set_visible_child_name("main_page")
        self.window.set_sensitive(True)

    def datafunction_checkbox(self, column, cell, model, iter, data):
        cell.set_property("activatable", True)
        checked = model.get_value(iter, PKG_CHECKED)
        if (checked):
            cell.set_property("active", True)
        else:
            cell.set_property("active", False)

    def treeview_row_activated(self, treeview, path, view_column):
        self.toggled(None, path)

    def toggled(self, renderer, path):
        iter = self.model.get_iter(path)
        if iter is not None:
            checked = self.model.get_value(iter, PKG_CHECKED)
            self.model.set_value(iter, PKG_CHECKED, not(checked))

        iter = self.model.get_iter_first()
        num_selected = 0
        while iter is not None:
            checked = self.model.get_value(iter, PKG_CHECKED)
            if (checked):
                num_selected = num_selected + 1
            iter = self.model.iter_next(iter)
        if num_selected > 0:
            self.action_button.set_sensitive(True)
        else:
            self.action_button.set_sensitive(False)

    def install(self, button):
        if self.transaction_running:
            return
        self.transaction_running = True
        self.window.set_sensitive(False)

        foreign_packages = []
        iter_ = self.model.get_iter_first()
        while iter_ is not None:
            if self.model.get_value(iter_, PKG_CHECKED):
                foreign_packages.append(self.model.get_value(iter_, PKG_ID))
            iter_ = self.model.iter_next(iter_)

        heading = _("Downgrading packages...") if self.downgrade_mode else _("Removing packages...")
        self.progress_dialog = Adw.AlertDialog(heading=heading)
        self.progress_bar = Gtk.ProgressBar(show_text=True)
        self.progress_bar.set_size_request(340, -1)
        self.progress_dialog.set_extra_child(self.progress_bar)
        self.progress_dialog.present(self.window)

        # This window is unprivileged: aptkit asks for the authorization itself
        try:
            client = aptkit.client.AptClient()
            if self.downgrade_mode:
                transaction = client.downgrade_packages(foreign_packages)
            else:
                transaction = client.remove_packages(foreign_packages)

            transaction.connect("progress-changed", self.on_progress)
            transaction.connect("status-details-changed", self.on_status_details)
            transaction.connect("error", self.on_error)
            transaction.connect("finished", self.on_finished)
            transaction.run()
        except Exception as error:
            # e.g. the authentication dialog was dismissed
            print(error, file=sys.stderr)
            self.progress_dialog.force_close()
            self.transaction_running = False
            self.window.set_sensitive(True)

    def on_progress(self, transaction, progress):
        self.progress_bar.set_fraction(progress / 100.0)

    def on_status_details(self, transaction, details):
        if details:
            self.progress_bar.set_text(details)

    def on_error(self, transaction, error_code, error_details):
        self.progress_dialog.force_close()
        self.transaction_running = False
        self.window.set_sensitive(True)
        err = Adw.AlertDialog(heading=_("Error"), body=error_details)
        err.add_response("ok", _("OK"))
        err.set_default_response("ok")
        err.set_close_response("ok")
        err.present(self.window)

    def on_finished(self, transaction, exit_state):
        self.progress_dialog.force_close()
        self.transaction_running = False
        if exit_state == aptkit.enums.EXIT_CANCELLED:
            self.window.set_sensitive(True)
        else:
            self.load_foreign_packages()

    def select_all(self, button):
        iter_ = self.model.get_iter_first()
        while iter_ is not None:
            self.model.set_value(iter_, PKG_CHECKED, self.select_button_selects_all)
            iter_ = self.model.iter_next(iter_)
        self.select_button_selects_all = not self.select_button_selects_all
        if self.select_button_selects_all:
            self.select_button.set_label(_("Select All"))
            self.action_button.set_sensitive(False)
        else:
            self.select_button.set_label(_("Clear"))
            self.action_button.set_sensitive(True)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "remove"
    app = Foreign_Browser(mode)
    app.run(None)
