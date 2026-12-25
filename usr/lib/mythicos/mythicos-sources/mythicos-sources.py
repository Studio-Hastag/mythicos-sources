#!/usr/bin/python3
import base64
import configparser
import contextlib
import datetime
import gettext
import glob
import gnupg
import json
import locale
import os
import re
import requests
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import argparse
import aptkit.client
import aptkit.enums

import gi
from gi.repository import GLib
GLib.set_prgname("mythicos-sources")

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Gtk, Gdk, Gio, Pango, Adw

import aptsources.sourceslist
import repolib

from io import BytesIO

import apt
import apt_pkg

import helper_client
from helper_client import HelperCancelled, HelperError

# This program is unprivileged: every change goes through the helper. repolib would
# otherwise try to save files by itself (and ask for a password) while loading them.
repolib.SourceFile.save = lambda self: None

BUTTON_LABEL_MAX_LENGTH = 30

# Used when launched by synaptic (via software-properties-gtk).
# The return code tells synaptic to refresh the cache if sources have changed
# If we try to refresh ourselves in this scenario, apt.Cache gets stuck waiting
# for synaptic to exit...
disable_refresh = False
sources_changed = False

FLAG_PATH = "/usr/share/iso-flag-png/%s.png"
FLAG_SIZE = 16

additional_repositories_file = "/etc/apt/sources.list.d/additional-repositories.list"
additional_repositories_sources_file = "/etc/apt/sources.list.d/additional-repositories.sources"

# User agent used by pycurl requests
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

# i18n
APP = 'mythicos-sources'
LOCALE_DIR = "/usr/share/mythicos/locale"
locale.bindtextdomain(APP, LOCALE_DIR)
gettext.bindtextdomain(APP, LOCALE_DIR)
gettext.textdomain(APP)
_ = gettext.gettext

def signal_handler(signum, _):
    print("")
    sys.exit(128 + signum)

signal.signal(signal.SIGINT, signal_handler)

def remove_ppa_cli(line, codename, forceYes):
    if line.startswith("ppa:"):
        user, sep, ppa_name = line.split(":")[1].partition("/")
        ppa_name = ppa_name or "ppa"
        try:
            ppa_info = get_ppa_info_from_lp(user, ppa_name, codename)
            print(_("You are about to remove the following PPA:"))
            if ppa_info["description"] is not None:
                print(" %s" % (ppa_info["description"]))
            print(_(" More info: %s") % str(ppa_info["web_link"]))

            if sys.stdin.isatty():
                if not forceYes:
                    print(_("Press Enter to continue or Ctrl+C to cancel"))
                    sys.stdin.readline()
            else:
                if not forceYes:
                    print(_("Unable to prompt for response.  Please run with -y"))
                    sys.exit(1)

        except KeyboardInterrupt as detail:
            print (_("Cancelling..."))
            sys.exit(1)
        except Exception as detail:
            print (_("Cannot get info about PPA: '%s'.") % detail)

        # Remove the PPA from sources.list.d
        try:
            helper_client.call("remove-ppa", {"owner": user, "name": ppa_name})
        except HelperError as detail:
            print (_("failed to remove PPA: '%s'") % detail)

    elif line.startswith("deb ") or line.startswith("http"):
        # Remove the repository from sources.list.d
        try:
            helper_client.call("remove-repository", {"line": expand_http_line(line, codename)})
        except HelperError as detail:
            print (_("failed to remove repository: '%s'") % detail)


def add_ppa_cli(line, codename, forceYes, use_ppas):

    if line.startswith("ppa:"):
        if use_ppas != "true":
            print(_("Adding PPAs is not supported"))
            sys.exit(1)
        user, sep, ppa_name = line.split(":")[1].partition("/")
        ppa_name = ppa_name or "ppa"
        try:
            ppa_info = get_ppa_info_from_lp(user, ppa_name, codename)
        except Exception as detail:
            print (_("Cannot add PPA: '%s'.") % detail)
            sys.exit(1)

        if "private" in ppa_info and ppa_info["private"]:
            print(_("Adding private PPAs is not supported currently"))
            sys.exit(1)

        print(_("You are about to add the following PPA:"))
        if ppa_info["description"] is not None:
            print(" %s" % (ppa_info["description"]))
        print(_(" More info: %s") % str(ppa_info["web_link"]))

        if sys.stdin.isatty():
            if not(forceYes):
                print(_("Press Enter to continue or Ctrl+C to cancel"))
                sys.stdin.readline()
        else:
            if not(forceYes):
                print(_("Unable to prompt for response.  Please run with -y"))
                sys.exit(1)

        # Add the key and the PPA
        key_data = fetch_remote_key(ppa_info["signing_key_fingerprint"])
        if key_data is None:
            print(_("Could not retrieve this key from the key server."))
            sys.exit(1)
        try:
            helper_client.call("add-ppa", ppa_parameters(user, ppa_name, ppa_info, key_data))
        except HelperError as detail:
            print (_("Cannot add PPA: '%s'.") % detail)
            sys.exit(1)

    elif line.startswith("deb ") | line.startswith("http"):
        line = expand_http_line(line, codename)
        if repo_malformed(line):
            print(_("Malformed input, repository not added."))
            sys.exit(1)
        if repo_exists(line):
            print(_("Repository already exists."))
            #sys.exit(1) # from a result-oriented view it's not a fail
        else:
            try:
                helper_client.call("add-repository", {"line": line})
            except HelperError as detail:
                print(detail)
                sys.exit(1)

@contextlib.contextmanager
def gnupg_home():
    """A throwaway GnuPG directory, so the user's own keyring is left alone."""
    with tempfile.TemporaryDirectory(prefix="mythicos-sources-") as home:
        try:
            yield home
        finally:
            subprocess.run(["gpgconf", "--homedir", home, "--kill", "all"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def normalize_fingerprint(fingerprint):
    """Returns a key ID or fingerprint in raw form, or None if it isn't one."""
    fingerprint = re.sub(r"\s+", "", fingerprint).upper().removeprefix("0X")
    return fingerprint if re.fullmatch(r"[0-9A-F]{16}|[0-9A-F]{40}|[0-9A-F]{64}", fingerprint) else None

def fetch_remote_key(fingerprint):
    """Downloads a public key from the key server. Returns its data, or None."""
    fingerprint = normalize_fingerprint(fingerprint)
    if fingerprint is None:
        return None
    with gnupg_home() as home:
        cmd = ["gpg", "--homedir", home, "--batch"]
        if os.environ.get("http_proxy"):
            cmd += ["--keyserver-options", "honor-http-proxy"]
        cmd += ["--keyserver", "hkps://keyserver.ubuntu.com:443"]
        try:
            subprocess.run(cmd + ["--recv-keys", fingerprint], check=True, timeout=60)
            data = subprocess.run(["gpg", "--homedir", home, "--batch", "--export", fingerprint],
                                  check=True, stdout=subprocess.PIPE).stdout
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return None
    return data or None

def read_local_key(filename):
    """Returns the data of a key file, or None if it holds no key."""
    if not os.path.isfile(filename) or os.path.getsize(filename) > 1024 * 1024:
        return None
    with gnupg_home() as home:
        if not gnupg.GPG(gnupghome=home).scan_keys(filename):
            return None
    with open(filename, "rb") as f:
        return f.read()

def encode_key(data):
    return base64.b64encode(data).decode()

def ppa_parameters(owner, name, ppa_info, key_data):
    return {"owner": owner, "name": name,
            "fingerprint": ppa_info["signing_key_fingerprint"],
            "key": encode_key(key_data)}

def find_official_file(name):
    # The official repositories are either in DEB822 (.sources) or in the one-line-style (.list) format
    for extension in ["sources", "list"]:
        path = "/etc/apt/sources.list.d/%s.%s" % (name, extension)
        if os.path.exists(path):
            return path
    return None

def read_sources_lines(path):
    # Returns the repositories of a sources file as one-line-style lines, whatever its format
    with open(path, 'r', encoding="utf-8", errors="ignore") as f:
        content = f.read()
    if not path.endswith(".sources"):
        return [line.strip() for line in content.splitlines()]
    lines = []
    for stanza in re.split(r"\n\s*\n", content):
        fields = {}
        for line in stanza.splitlines():
            if ":" in line and not line.startswith("#"):
                key, value = line.split(":", 1)
                fields[key.strip().lower()] = value.strip()
        for repo_type in fields.get("types", "").split():
            for uri in fields.get("uris", "").split():
                for suite in fields.get("suites", "").split():
                    lines.append("%s %s %s %s" % (repo_type, uri, suite, fields.get("components", "")))
    return lines

def repo_malformed(line):
    r = re.compile(r'(?:deb|deb-src)\s+(?:\[[^\]]+\]\s+)?\w+:/\S+?/?\s+\S+')
    match_line = r.match(line)
    if not match_line:
        return True
    return False

def repo_exists(line):
    r = re.compile(r'^[#\s]*(\S+)\s*(?:\[.*\])? \w+:/(\S+?)/? (.+)')
    match_line = r.match(line.strip())
    if match_line:
        repositories = [repository.line for repository in aptsources.sourceslist.SourcesList().list]
        for path in glob.glob("/etc/apt/sources.list.d/*.sources"):
            repositories += read_sources_lines(path)
        for repository in repositories:
            match_repo = r.match(repository.strip())
            if not match_repo:
                continue
            if match_repo.group(1, 2) == match_line.group(1, 2):
                if match_repo.group(3) == match_line.group(3):
                    return True
                repo_args = match_repo.group(3).split(" ")
                line_args = match_line.group(3).split(" ")
                if repo_args[0] == line_args[0]:
                    for arg in line_args[1:]:
                        if arg in repo_args[1:]:
                            return True
    return False

def retrieve_ppa_url(url):
    try:
        data = requests.get(url, timeout=10)
    except requests.exceptions.ConnectTimeout:
        raise PPAException(_("Connection timed out, check your connection or try again later."))
    except requests.exceptions.SSLError:
        raise PPAException(_("Failed to establish a secure connection."))
    except Exception as e:
        raise PPAException(_("Failed to download the PPA: %s.") % e)
    return data

def get_ppa_info_from_lp(owner_name, ppa_name, base_codename):
    try:
        data = retrieve_ppa_url("https://launchpad.net/api/1.0/~%s/+archive/%s" % (owner_name, ppa_name))
    except PPAException as e:
        raise PPAException(e.value)
    if not data.ok:
        raise PPAException(_("No supported PPA of this name was found."))
    try:
        json_data = data.json()
    except json.decoder.JSONDecodeError:
        raise PPAException(_("No supported PPA of this name was found."))

    # Make sure the PPA supports our base release
    try:
        data = retrieve_ppa_url("https://ppa.launchpadcontent.net/%s/%s/ubuntu/dists/%s" % (owner_name, ppa_name, base_codename))
    except PPAException as e:
        raise PPAException(e.value)
    if not data.ok:
        raise PPAException(_("This PPA does not support %s") % base_codename)

    return json_data

def encode(s):
    return re.sub("[^a-zA-Z0-9_-]", "_", s)

def expand_ppa_line(abrev, distro_codename):
    # leave non-ppa: lines unchanged
    if not abrev.startswith("ppa:"):
        return (abrev, None)
    # FIXME: add support for dependency PPAs too (once we can get them
    #        via some sort of API, see LP #385129)
    abrev = abrev.split(":")[1]
    ppa_owner = abrev.split("/")[0]
    try:
        ppa_name = abrev.split("/")[1]
    except IndexError:
        ppa_name = "ppa"
    ppa_id = "%s-%s-%s" % (encode(ppa_owner), encode(ppa_name), distro_codename)
    source_path = f"/etc/apt/sources.list.d/{ppa_id}.list"
    key_path = f"/etc/apt/keyrings/{ppa_id}.gpg"
    line = f"deb [signed-by={key_path}] https://ppa.launchpadcontent.net/{ppa_owner}/{ppa_name}/ubuntu {distro_codename} main"
    return (line, source_path, key_path)

def expand_http_line(line, distro_codename):
    """
    short cut - this:
      apt-add-repository http://packages.medibuntu.org free non-free
    same as
      apt-add-repository 'deb http://packages.medibuntu.org/ base_codename free non-free'
    """
    if not line.startswith("http"):
        return line
    repo = line.split()[0]
    try:
        areas = line.split(" ",1)[1]
    except IndexError:
        areas = "main"
    line = "deb %s %s %s" % ( repo, distro_codename, areas )
    return line

def repo_key_path(uri):
    """
    Returns the key path for a given repository URI for enabled sources.

    NOTE: Must load all the sources with repolib.load_all_sources() once before
    calling this.
    """
    uri = uri.removesuffix("/")
    for source in repolib.sources.values():
        if source.enabled == repolib.AptSourceEnabled.FALSE or not source.signed_by:
            continue
        for u in source.uris:
            if uri == u.removesuffix("/"):
                return source.signed_by
    return None

def _component_row_toggled(row, gparam):
    application = row.application
    component = row.component
    if not application._interface_loaded:
        return
    if row.signal_handled:
        row.signal_handled = False
        return
    if row.get_active() and os.path.exists("/etc/linuxmint/info"):
        if component.name in ["romeo", "unstable"]:
            if application.show_confirmation_dialog(_("Unstable repositories publish packages which are not tested yet. Unless you are participating in beta-testing, you should not enable this repository. Are you sure you want to enable it?"), yes_no=True):
                component.selected = row.get_active()
                application.apply_official_sources()
            else:
                row.signal_handled = True
                row.set_active(not row.get_active())
        else:
            component.selected = row.get_active()
            application.apply_official_sources()
    else:
        component.selected = row.get_active()
        application.apply_official_sources()

def create_component_switch_row(application, component, window):
    # AdwSwitchRow is a final type in libadwaita and cannot be subclassed,
    # so we build a plain Adw.SwitchRow and attach our state to it.
    row = Adw.SwitchRow()
    row.application = application
    row.component = component
    row.window_object = window
    row.signal_handled = False
    row.set_title(component.description)
    row.set_active(component.selected)
    row.connect("notify::active", _component_row_toggled)
    return row

class PPAException(Exception):
    def __init__(self, value):
        super().__init__(value)
        self.value = value

    def __str__(self):
        return str(self.value)

def format_fingerprint(fingerprint):
    """Format a raw fingerprint like the 'pub' values of mythicos-sources.conf:
    groups of 4 characters, with an extra space in the middle of a 40-char one."""
    fingerprint = re.sub(r"\s+", "", fingerprint).upper()
    groups = [fingerprint[i:i + 4] for i in range(0, len(fingerprint), 4)]
    if len(groups) == 10:
        return " ".join(groups[:5]) + "  " + " ".join(groups[5:])
    return " ".join(groups)

class Component:
    """An optional component (e.g. backports, unstable) of the official repositories."""
    def __init__(self, name, description, selected):
        self.name = name
        self.description = description
        self.selected = selected
        self.widget = None

    def set_widget(self, widget):
        self.widget = widget

class Key:
    """A key (or a set of keyrings holding it) known to APT."""
    def __init__(self, pub, uid, paths, removable, sources):
        self.pub = pub
        self.uid = uid
        self.paths = paths
        self.removable = removable
        self.sources = sources

    def get_name(self):
        name = "<b>%s</b>\n%s" % (GLib.markup_escape_text(self.pub), GLib.markup_escape_text(self.uid))
        if self.sources:
            name += "\n<small>%s</small>" % GLib.markup_escape_text(", ".join(sorted(set(self.sources))))
        return name

    def delete(self, run):
        if self.removable:
            run("remove-key", {"fingerprint": self.pub.replace(" ", "")})

class Source:
    """Wrapper around a repolib source (repository or PPA) for the user interface."""
    def __init__(self, application, repo):
        self.application = application
        self.repo = repo
        path = getattr(repo.file, "path", None)
        self.filename = str(path) if path else "/etc/apt/sources.list.d/%s.sources" % repo.file.name
        self.is_ppa = False
        self.ppa_owner = None
        self.ppa_name = None
        uri = repo.uris[0] if repo.uris else ""
        match = re.search(r"://ppa\.launchpad(?:content)?\.net/([^/]+)/([^/]+)", uri)
        if match:
            self.is_ppa = True
            self.ppa_owner = match.group(1)
            self.ppa_name = match.group(2)
            name = "ppa:%s/%s" % (self.ppa_owner, self.ppa_name)
        else:
            suites = " ".join(repo.suites) if repo.suites else ""
            components = " ".join(repo.components) if repo.components else ""
            name = " ".join(part for part in [uri, suites, components] if part)
            types = [str(getattr(t, "value", t)) for t in (repo.types or [])]
            if types == ["deb-src"]:
                name = "deb-src " + name
        self.ui_name = GLib.markup_escape_text(name)

    def is_enabled(self):
        return self.repo.enabled == repolib.AptSourceEnabled.TRUE

    def identity(self):
        return {"file": os.path.basename(self.filename), "ident": self.repo.ident}

    def switch(self):
        enabled = not self.is_enabled()
        if self.application.run_privileged("set-enabled", dict(self.identity(), enabled=enabled)) is None:
            return False
        self.repo.enabled = enabled
        self.application.enable_reload_button()
        return True

    def delete(self):
        # The helper also removes the key of a PPA
        if self.application.run_privileged("remove-source", self.identity()) is None:
            return False
        self.application.enable_reload_button()
        return True

class Application(Adw.Application):
    def __init__(self, os_codename):
        super().__init__(application_id="fr.hastag.mythicos.sources", flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.os_codename = os_codename
        self.main_window = None

    def do_activate(self):
        if self.main_window is not None:
            self.main_window.present()
            return

        parser = argparse.ArgumentParser(description="Software sources for MythicOS")
        parser.add_argument("-n", "--no-update", action="store_true", help="Disable cache refresh prompting")
        args = parser.parse_known_args()

        try:
            known_args = args[0]
            global disable_refresh
            disable_refresh = known_args.no_update
        except (AttributeError, IndexError) as e:
            print(e)

        # Prevent settings from being saved until the interface is fully loaded
        self._interface_loaded = False
        self._currently_applying_sources = False

        glade_file = "/usr/lib/mythicos/mythicos-sources/mythicos-sources.ui"

        self.builder = Gtk.Builder()
        self.builder.set_translation_domain("mythicos-sources")
        self.builder.add_from_file(glade_file)
        self.main_window = self.builder.get_object("main_window")
        self.main_window.set_application(self)
        self.status_stack = self.builder.get_object("status_stack")

        self.main_window.set_title(_("Software Sources"))

        self.main_window.set_icon_name("mythicos-sources")

        self.scale = self.main_window.get_scale_factor()

        self._official_repositories_page = self.builder.get_object("official_repositories_page")

        self.builder.get_object("reload_button").connect("clicked", self.update_cache)

        config_parser = configparser.RawConfigParser()
        config_parser.read("/usr/share/mythicos/mythicos-sources/%s/mythicos-sources.conf" % self.os_codename)
        self.config = {}
        self.optional_components = []
        self.system_keys = []
        for section in config_parser.sections():
            if section.startswith("optional_component"):
                component_name = config_parser.get(section, "name")
                component_description = config_parser.get(section, "description")
                if component_name in ["backport", "backports"]:
                    component_description = "%s (%s)" % (_("Backported packages"), component_name)
                elif component_name in ["romeo", "unstable"]:
                    component_description = "%s (%s)" % (_("Unstable packages"), component_name)
                component = Component(component_name, component_description, False)
                self.optional_components.append(component)
            elif section.startswith("key"):
                self.system_keys.append(config_parser.get(section, "pub"))
            else:
                self.config[section] = {}
                for param in config_parser.options(section):
                    self.config[section][param] = config_parser.get(section, param)

        if self.config["general"]["use_ppas"] == "false":
            self.builder.get_object("main_stack").remove(self.builder.get_object("ppas_page"))


        self.selected_components = []
        if len(self.optional_components) > 0:
            for component in self.optional_components:
                row = create_component_switch_row(self, component, self.main_window)
                component.set_widget(row)
                self.builder.get_object("box_optional_components").add(row)

        if "debian" in self.config["mirrors"]["base_default"]:
            self.base_name = "Debian"
        else:
            self.base_name = "Ubuntu"

        self.read_source_lists()

        # PPAs, repositories and keys are shown as libadwaita rows
        self._group_ppa = self.builder.get_object("group_ppa")
        self._ppa_rows = []
        self.refresh_ppa_model()

        self._group_repository = self.builder.get_object("group_repository")
        self._repository_rows = []
        self.refresh_repository_model()

        self._group_keys = self.builder.get_object("group_keys")
        self._keys_rows = []
        self.load_keys()

        self.detect_official_sources()

        self.builder.get_object("revert_button").connect("clicked", self.revert_to_default_sources)

        self.main_window.connect("close-request", lambda w: self.quit())



        self.builder.get_object("button_ppa_add").connect("clicked", self.add_ppa)

        self.builder.get_object("button_repository_add").connect("clicked", self.add_repository)

        self.builder.get_object("button_keys_add").connect("clicked", self.add_key)
        self.builder.get_object("button_keys_fetch").connect("clicked", self.fetch_key)

        self.builder.get_object("button_mergelist").connect("activated", self.fix_mergelist)
        self.builder.get_object("button_purge").connect("activated", self.fix_purge)
        self.builder.get_object("button_duplicates").connect("activated", self.remove_duplicates)
        self.builder.get_object("button_fix_missing_keys").connect("activated", self.fix_missing_keys)
        self.builder.get_object("button_remove_foreign").connect("activated", self.remove_foreign)
        self.builder.get_object("button_downgrade_foreign").connect("activated", self.downgrade_foreign)

        self.builder.get_object("source_code_switch").connect("notify::active", self.apply_official_sources)
        self.builder.get_object("debug_symbol_switch").connect("notify::active", self.apply_official_sources)

        # From now on, we handle modifications to the settings and save them when they happen
        self._interface_loaded = True
        self.main_window.present()

        if find_official_file("official-package-repositories") is None:
            GLib.idle_add(self.generate_missing_sources)

    def _run_in_main_loop(self, argv, data):
        # Keep the window alive while the authentication dialog is open
        process = Gio.Subprocess.new(argv, Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE)
        result = []
        loop = GLib.MainLoop()
        def on_finish(proc, res):
            try:
                output = proc.communicate_finish(res)[1]
                code = proc.get_exit_status() if proc.get_if_exited() else 1
                result.append((code, output.get_data() if output else b""))
            except GLib.Error as error:
                print(error, file=sys.stderr)
                result.append((1, b""))
            loop.quit()
        process.communicate_async(GLib.Bytes.new(data), None, on_finish)
        loop.run()
        return result[0]

    def run_privileged(self, action, params=None):
        """Runs a helper action. Returns its result, or None if it didn't happen."""
        self.main_window.set_sensitive(False)
        try:
            return helper_client.call(action, params, runner=self._run_in_main_loop)
        except HelperCancelled:
            return None
        except (HelperError, GLib.Error) as error:
            self.main_window.set_sensitive(True)
            self.show_error_dialog("%s\n\n%s" % (_("The change could not be applied."), error))
            return None
        finally:
            self.main_window.set_sensitive(True)

    def reload_sources(self):
        self.read_source_lists()
        self.refresh_ppa_model()
        self.refresh_repository_model()
        self.load_keys()

    def _clear_rows(self, group, rows):
        for row in rows:
            group.remove(row)
        rows.clear()

    def _make_icon_button(self, icon_name, tooltip, callback):
        button = Gtk.Button(icon_name=icon_name, tooltip_text=tooltip, valign=Gtk.Align.CENTER)
        button.add_css_class("flat")
        button.connect("clicked", callback)
        return button

    def _create_source_row(self, source, remove_callback):
        row = Adw.SwitchRow()
        row.set_title(source.ui_name)
        row.set_active(source.is_enabled())
        row.source = source
        if source.is_ppa:
            browse = self._make_icon_button("system-search-symbolic", _("Browse..."), lambda button: self.examine_ppa(source))
            browse.set_sensitive(source.is_enabled())
            row.browse_button = browse
            row.add_suffix(browse)
        row.add_suffix(self._make_icon_button("user-trash-symbolic", _("Remove"), lambda button: remove_callback(source)))
        row.connect("notify::active", self.on_source_row_toggled)
        return row

    def on_source_row_toggled(self, row, gparam):
        source = row.source
        if row.get_active() == source.is_enabled():
            return
        if not source.switch():
            row.set_active(source.is_enabled())
        browse = getattr(row, "browse_button", None)
        if browse is not None:
            browse.set_sensitive(source.is_enabled())

    def refresh_repository_model(self):
        self._clear_rows(self._group_repository, self._repository_rows)
        for source in sorted(self.sources, key=lambda src: src.ui_name.lower()):
            row = self._create_source_row(source, self.remove_repository)
            self._group_repository.add(row)
            self._repository_rows.append(row)

    def refresh_ppa_model(self):
        self._clear_rows(self._group_ppa, self._ppa_rows)
        for ppa in sorted(self.ppas, key=lambda src: src.ui_name.lower()):
            row = self._create_source_row(ppa, self.remove_ppa)
            self._group_ppa.add(row)
            self._ppa_rows.append(row)

    def refresh_keys_rows(self):
        self._clear_rows(self._group_keys, self._keys_rows)
        for key in sorted(self.keys, key=lambda k: k.pub):
            row = Adw.ActionRow()
            row.set_title(GLib.markup_escape_text(key.pub))
            subtitle = [GLib.markup_escape_text(key.uid)] if key.uid else []
            if key.sources:
                subtitle.append(GLib.markup_escape_text(", ".join(sorted(set(key.sources)))))
            row.set_subtitle("\n".join(subtitle))
            row.set_subtitle_selectable(True)
            if key.removable:
                row.add_suffix(self._make_icon_button("user-trash-symbolic", _("Remove"), lambda button, key=key: self.remove_key(key)))
            self._group_keys.add(row)
            self._keys_rows.append(row)

    def read_source_lists(self):
        repolib.load_all_sources()
        self.repositories = []
        self.ppas = []
        self.sources = []
        for name in repolib.sources:
            repo = repolib.sources[name]
            if repo.file.name in ['official-package-repositories',
                             'official-source-repositories',
                             'official-dbgsym-repositories']:
                continue
            selected = repo.enabled
            source = Source(self, repo)
            if "://ppa.launchpad" in repo.uris[0] and self.config["general"]["use_ppas"] != "false":
                self.ppas.append(source)
            else:
                self.sources.append(source)

    def set_button_text(self, label, text):
        label.set_text(text)
        if len(text) > BUTTON_LABEL_MAX_LENGTH:
            label.set_tooltip_text(text)
            label.set_max_width_chars(BUTTON_LABEL_MAX_LENGTH)
            label.set_ellipsize(Pango.EllipsizeMode.END)

    def remove_foreign(self, widget):
        subprocess.Popen(["/usr/lib/mythicos/mythicos-sources/foreign_packages.py", "remove"])

    def downgrade_foreign(self, widget):
        subprocess.Popen(["/usr/lib/mythicos/mythicos-sources/foreign_packages.py", "downgrade"])

    def fix_purge(self, widget):
        cache = apt.Cache()
        residual = [pkg.name for pkg in cache
                    if pkg._pkg.current_state == apt_pkg.CURSTATE_CONFIG_FILES]
        message = _("There is no more residual configuration on the system.")
        if not residual:
            self.show_confirmation_dialog(message, affirmation=True)
            return

        def on_finished(transaction, exit_state):
            self.on_cache_update_finished(transaction, exit_state)
            if exit_state == aptkit.enums.EXIT_SUCCESS:
                self.show_confirmation_dialog(message, affirmation=True)

        # aptkit is a privileged service with its own authorization
        self.run_transaction(lambda client: client.commit_packages([], [], [], residual, [], []), on_finished)

    def fix_mergelist(self, widget):
        if self.run_privileged("clean-lists") is None:
            return
        self.show_confirmation_dialog(_("The problem was fixed. Please reload the cache."), affirmation=True)
        self.enable_reload_button()

    def remove_duplicates(self, widget):
        result = self.run_privileged("remove-duplicates")
        if result is None:
            return
        if result.get("found"):
            self.show_confirmation_dialog(_("Duplicate entries were removed. Please reload the cache."), affirmation=True)
            self.enable_reload_button()
            self.reload_sources()
        else:
            self.show_confirmation_dialog(_("No duplicate entries were found."), affirmation=True)

    def fix_missing_keys(self, widget):
        #get paths from apt
        apt_pkg.init()
        trusted = apt_pkg.config.find_file("Dir::Etc::trusted")
        trustedparts = apt_pkg.config.find_dir("Dir::Etc::trustedparts")
        lists = apt_pkg.config.find_dir("Dir::State::lists")
        if not os.path.isdir(trustedparts) or not os.path.isdir(lists):
            self.show_confirmation_dialog(_("Error with your APT configuration, you may have to reload the cache first."), affirmation=True)
            return

        self.main_window.set_cursor_from_name("wait")

        cmd_stub = ["gpg", "--no-default-keyring", "--no-options"]
        keyrings = [trusted] + glob.glob("%s*.gpg" % trustedparts)
        for keyring in keyrings:
            if not keyring or not os.path.isfile(keyring):
                continue
            cmd_stub.extend(["--keyring", keyring])

        # build repository list
        class RepositoryInfo():
            def __init__(self, path, uri):
                self.path = path
                self.uri = uri
                self.added = False
                self.missing = False

        repositories = []
        tempdir = tempfile.TemporaryDirectory(prefix="mythicos-sources-")
        found_keys = []
        apt_source_list = apt_pkg.SourceList()
        apt_source_list.read_main_list()
        for metaindex in apt_source_list.list:
            # can't seem to get the metaindex filename from apt_pkg so rebuild it:
            filename = apt_pkg.uri_to_filename("%sdists/%s/" % (metaindex.uri, metaindex.dist))
            path = os.path.join(lists, filename + "InRelease")
            if not os.path.isfile(path):
                path = os.path.join(lists, filename + "Release")
                if not os.path.isfile(path):
                    path = None
            if not path:
                print("W: Release file missing for %s, trying to retrieve" % metaindex.uri)
                data = requests.get("%sdists/%s/InRelease" % (metaindex.uri, metaindex.dist))
                data_gpg = None
                if not data.ok:
                    data = requests.get("%sdists/%s/Release" % (metaindex.uri, metaindex.dist))
                    data_gpg = requests.get("%sdists/%s/Release.gpg" % (metaindex.uri, metaindex.dist))
                if data.ok and (not data_gpg or data_gpg.ok):
                    filename_stub = apt_pkg.uri_to_filename("%sdists/%s/" % (metaindex.uri, metaindex.dist))
                    if data_gpg:
                        path = os.path.join(tempdir.name, filename_stub + "Release")
                        with open(path + ".gpg", "w") as f:
                            f.write(data_gpg.text)
                    else:
                        path = os.path.join(tempdir.name, filename_stub + "InRelease")
                    with open(path, "w") as f:
                        f.write(data.text)
            if path:
                repositories.append(RepositoryInfo(path, metaindex.uri))
            else:
                print("E: Could not retrieve release file for %s" % metaindex.uri, file=sys.stderr)

        r = re.compile(r"^gpg\:\s+using \S+ key (.+)$", re.MULTILINE | re.IGNORECASE)
        # try to verify all repository lists using gpg
        repolib.load_all_sources()
        for repository in repositories:
            # if the repository is "signed-by", just check that the key file is present
            uri = repository.uri
            key_path = repo_key_path(uri)
            if key_path:
                print(f"{uri} is signed by {key_path}")
                if os.path.exists(key_path):
                    print("  Key found.")
                    continue
                else:
                    print("  Key is missing.")
            if repository.path.endswith("_InRelease"):
                command = cmd_stub + (["--verify", repository.path])
            else:
                command = cmd_stub + (["--verify", repository.path + ".gpg", repository.path])
            with gnupg_home() as home:
                result = subprocess.run(command, stderr=subprocess.PIPE, env={"LC_ALL": "C", "GNUPGHOME": home})
            if result.returncode == 2:
                # missing key
                repository.missing = True
                message = result.stderr.decode()
                try:
                    # parse gpg output for key id or fingerprint
                    key = r.search(message).group(1)
                    key = re.sub(r"\s", "", key)
                    # get key from keyserver
                    data = fetch_remote_key(key)
                    # Only keys under /etc/apt can be installed
                    path = str(key_path) if key_path else None
                    if data is None or (path and not path.startswith(("/etc/apt/keyrings/", "/etc/apt/trusted.gpg.d/"))):
                        raise ValueError("Retrieving key %s failed" % key)
                    found_keys.append({"data": encode_key(data), "path": path})
                    repository.added = True
                except (AttributeError, IndexError):
                    print("E: Could not identify the key in the output:\n\n%s" % message, file=sys.stderr)
                    continue
                except ValueError as e:
                    print("E: %s" % str(e), file=sys.stderr)
                    continue

        tempdir.cleanup()

        self.main_window.set_cursor(None)

        # A single privileged call, hence a single password prompt
        if found_keys:
            # Several repositories may need the same missing file
            unique = {key["path"] or key["data"]: key for key in found_keys}
            if self.run_privileged("install-keys", {"keys": list(unique.values())}) is None:
                return

        keys_added = [x.uri for x in repositories if x.added]
        keys_missing = [x.uri for x in repositories if (x.missing and not x.added)]
        keys_missing_count = len(keys_missing)
        keys_added_count = len(keys_added)
        if keys_missing_count or keys_added_count:
            if not keys_missing_count:
                msg_info = _("All missing keys were successfully added.")
            else:
                msg_info = _("Not all missing keys could be found.")
            msg_log = ""
            if keys_added:
                msg_repos_added = _("Keys were added for the following repositories:")
                repo_list = "\n".join([' - %s' % uri for uri in keys_added])
                msg_log = "%s\n%s\n" % (msg_repos_added, repo_list)
            if keys_missing:
                msg_repos_missing = _("Keys are still missing for the following repositories:")
                msg_action = _("Add the remaining missing key(s) manually or remove the corresponding repositories or PPAs.")
                repo_list = "\n".join([' - %s' % uri for uri in keys_missing])
                if keys_added:
                    msg_log += "\n"
                msg_log = "%s%s\n%s\n\n%s\n" % (msg_log, msg_repos_missing, repo_list, msg_action)

            msg = "%s\n\n%s" % (msg_info, msg_log)
            if keys_added:
                msg += "\n%s" % _("Please reload the cache.")
                self.load_keys()
                self.enable_reload_button()
            self.show_confirmation_dialog(msg, affirmation=True)
        else:
            self.show_confirmation_dialog(_("No missing keys were found."), affirmation=True)

    def get_keyrings(self):
        apt_pkg.init_config()
        trustedparts = apt_pkg.config.find_dir("Dir::Etc::trustedparts")
        keyrings = [(path, True, []) for path in sorted(glob.glob("%s*" % trustedparts)) if os.path.isfile(path)]

        signed_by = {}
        for source in repolib.sources.values():
            if source.enabled == repolib.AptSourceEnabled.FALSE or not source.signed_by:
                continue
            signed_by.setdefault(str(source.signed_by), []).append(source.name)
        keyrings += [(path, False, signed_by[path]) for path in sorted(signed_by) if os.path.isfile(path)]

        return keyrings

    def load_keys(self):
        with gnupg_home() as home:
            self._scan_keys(gnupg.GPG(gnupghome=home))
        self.refresh_keys_rows()

    def _scan_keys(self, gpg):
        self.keys = []
        seen = {}
        for path, removable, sources in self.get_keyrings():
            try:
                scanned_keys = gpg.scan_keys(path)
            except Exception as e:
                print("W: Could not read keyring %s: %s" % (path, e), file=sys.stderr)
                continue
            for scanned_key in scanned_keys:
                pub = format_fingerprint(scanned_key["fingerprint"])
                if pub in self.system_keys:
                    continue
                if pub in seen:
                    if removable and seen[pub].removable:
                        seen[pub].paths.append(path)
                    seen[pub].sources += sources
                    continue
                uid = scanned_key["uids"][0] if scanned_key["uids"] else ""
                key = Key(pub, uid, [path], removable, list(sources))
                seen[pub] = key
                self.keys.append(key)

    def add_key(self, widget):
        dialog = Gtk.FileDialog()
        dialog.set_title(_("Open.."))
        filters = Gio.ListStore.new(Gtk.FileFilter)
        key_filter = Gtk.FileFilter()
        key_filter.set_name(_("Key files"))
        for pattern in ["*.asc", "*.gpg", "*.key", "*.pgp", "*.pub"]:
            key_filter.add_pattern(pattern)
        filters.append(key_filter)
        all_filter = Gtk.FileFilter()
        all_filter.set_name(_("All files"))
        all_filter.add_pattern("*")
        filters.append(all_filter)
        dialog.set_filters(filters)
        dialog.set_default_filter(key_filter)

        selected_file = [None]
        loop = GLib.MainLoop()
        def on_open_finish(dlg, res):
            try:
                selected_file[0] = dlg.open_finish(res)
            except Exception:
                selected_file[0] = None
            loop.quit()

        dialog.open(self.main_window, None, on_open_finish)
        loop.run()

        if selected_file[0] is None:
            return
        filename = selected_file[0].get_path()
        if not filename:
            return

        try:
            data = read_local_key(filename)
        except OSError as e:
            print("E: Could not import %s: %s" % (filename, e), file=sys.stderr)
            data = None

        if data is None:
            self.show_confirmation_dialog(_("No key could be imported from this file."), affirmation=True)
            return

        self.install_key(data)

    def install_key(self, data):
        if self.run_privileged("install-keys", {"keys": [{"data": encode_key(data), "path": None}]}) is None:
            return
        self.load_keys()
        self.enable_reload_button()

    def fetch_key(self, widget):
        fingerprint = self.show_entry_dialog(_("Please enter the fingerprint of the public key you want to download from keyserver.ubuntu.com:"), "")
        if fingerprint is None:
            return
        data = fetch_remote_key(fingerprint)
        if data is None:
            self.show_error_dialog(_("Could not retrieve this key from the key server."))
            return
        self.install_key(data)

    def remove_key(self, key):
        if (self.show_confirmation_dialog(_("Are you sure you want to permanently remove the selected keys?"), yes_no=True)):
            key.delete(self.run_privileged)
            self.load_keys()
            self.enable_reload_button()

    def add_repository(self, widget):
        start_line = ""
        default_line = "deb http://packages.domain.com/ %s main" % self.config["general"]["base_codename"]
        clipboard_text = self.get_clipboard_text("deb")
        if clipboard_text is not None:
            start_line = clipboard_text
        else:
            start_line = default_line

        line = self.show_entry_dialog(_("Please enter the name of the repository you want to add:"), start_line)
        if not line or line == default_line:
            return
        line = expand_http_line(line, self.config["general"]["base_codename"])
        if repo_malformed(line):
            self.show_confirmation_dialog(_("Malformed input, repository not added."), affirmation=True)
        else:
            if not repo_exists(line):
                # Add the repository in sources.list.d
                if self.run_privileged("add-repository", {"line": line}) is not None:
                    self.reload_sources()
                    self.enable_reload_button()
            else:
                self.show_confirmation_dialog(_("This repository is already configured, you cannot add it a second time."), affirmation=True)

    def add_ppa(self, widget):
        default_line = "ppa:ppa-owner/ppa-name"
        start_line = default_line
        clipboard_text = self.get_clipboard_text("ppa")
        if clipboard_text is None:
            clipboard_text = self.get_clipboard_text("https")
        if clipboard_text is not None:
            start_line = clipboard_text

        line = self.show_entry_dialog(_("Please enter the name or the URL of the PPA you want to add:"), start_line)
        if line:
            # If the user pasted the launchpad URL, parse that into a ppa: line
            if line.startswith("https://launchpad.net/"):
                match = re.match(r'https://launchpad.net/~(\S+)/\+archive/ubuntu/(\S+)', line.split("?", 1)[0])
                if match:
                    line = "ppa:%s/%s" % (match.group(1), match.group(2))
            try:
                if not line.startswith("ppa:") or line == default_line:
                    raise ValueError(_("The name of the PPA you entered isn't formatted correctly."))
                user, sep, ppa_name = line.split(":", 1)[1].partition("/")
                ppa_name = ppa_name or "ppa"
                ppa_info = get_ppa_info_from_lp(user, ppa_name, self.config["general"]["base_codename"])
            except Exception as error_msg:
                self.show_error_dialog(error_msg)
                return

            info_text = "%s\n\n%s\n\n%s\n\n%s" % (line,
                self.format_string(ppa_info["displayname"]),
                self.format_string(ppa_info["description"]), str(ppa_info["web_link"]))
            if self.show_confirm_ppa_dialog(ppa_info["displayname"], info_text):
                codename = self.config["general"]["base_codename"]
                deb_line = expand_ppa_line(line.strip(), codename)[0]
                if repo_exists(deb_line):
                    self.show_confirmation_dialog(_("This repository is already configured, you cannot add it a second time."), affirmation=True)
                    return
                data = fetch_remote_key(ppa_info["signing_key_fingerprint"])
                if data is None:
                    self.show_error_dialog(_("Could not retrieve this key from the key server."))
                    return
                if self.run_privileged("add-ppa", ppa_parameters(user, ppa_name, ppa_info, data)) is not None:
                    self.reload_sources()
                    self.enable_reload_button()


    def format_string(self, text):
        if text is None:
            text = ""
        text = text.replace("<", "&lt;").replace(">", "&gt;")
        return text

    def remove_repository(self, source):
        if (self.show_confirmation_dialog(_("Are you sure you want to permanently remove the selected repositories?"), yes_no=True)):
            if source.delete():
                self.reload_sources()

    def remove_ppa(self, source):
        if (self.show_confirmation_dialog(_("Are you sure you want to permanently remove the selected PPAs?"), yes_no=True)):
            if source.delete():
                self.reload_sources()

    def examine_ppa(self, source):
        try:
            codename = self.config["general"]["base_codename"]
            arch = subprocess.getoutput("dpkg --print-architecture")
            if source.is_enabled() and source.is_ppa:
                ppa_file = f"/var/lib/apt/lists/ppa.launchpadcontent.net_{source.ppa_owner}_{source.ppa_name}_ubuntu_dists_{codename}_main_binary-{arch}_Packages"
                legacy_ppa_file = f"/var/lib/apt/lists/ppa.launchpad.net_{source.ppa_owner}_{source.ppa_name}_ubuntu_dists_{codename}_main_binary-{arch}_Packages"
                if os.path.exists(ppa_file):
                    subprocess.Popen(["/usr/lib/mythicos/mythicos-sources/ppa_browser.py", codename, ppa_file, source.ppa_owner, source.ppa_name])
                elif os.path.exists(legacy_ppa_file):
                    subprocess.Popen(["/usr/lib/mythicos/mythicos-sources/ppa_browser.py", codename, legacy_ppa_file, source.ppa_owner, source.ppa_name])
                else:
                    print ("%s not found!" % ppa_file)
                    self.show_error_dialog(_("The content of this PPA is not available. Please refresh the cache and try again."))
        except Exception as detail:
            print (detail)

    def _run_alert_dialog(self, heading, body, responses, default_response, close_response):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        for resp_id, label, appearance in responses:
            dialog.add_response(resp_id, label)
            if appearance is not None:
                dialog.set_response_appearance(resp_id, appearance)
        dialog.set_default_response(default_response)
        dialog.set_close_response(close_response)
        result = [close_response]
        loop = GLib.MainLoop()
        def on_response(dlg, res):
            result[0] = dlg.choose_finish(res)
            loop.quit()
        dialog.choose(self.main_window, None, on_response)
        loop.run()
        return result[0]

    def show_confirmation_dialog(self, message, affirmation=None, yes_no=False):
        if affirmation is not None:
            self._run_alert_dialog(_("Information"), message, [("ok", _("OK"), Adw.ResponseAppearance.SUGGESTED)], "ok", "ok")
            return True
        if yes_no:
            res = self._run_alert_dialog(_("Confirmation"), message, [("no", _("No"), None), ("yes", _("Yes"), Adw.ResponseAppearance.DESTRUCTIVE)], "no", "no")
            return res == "yes"
        res = self._run_alert_dialog(_("Confirmation"), message, [("cancel", _("Cancel"), None), ("ok", _("OK"), Adw.ResponseAppearance.SUGGESTED)], "ok", "cancel")
        return res == "ok"

    def show_confirm_ppa_dialog(self, title, message):
        dialog = Adw.AlertDialog(heading=title)
        b = Gtk.TextBuffer()
        b.set_text(message)
        t = Gtk.TextView()
        t.set_buffer(b)
        t.set_editable(False)
        t.set_wrap_mode(Gtk.WrapMode.WORD)
        s = Gtk.ScrolledWindow()
        s.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        s.set_has_frame(True)
        s.set_size_request(480, 260)
        s.set_child(t)
        dialog.set_extra_child(s)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("ok", _("OK"))
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("ok")
        dialog.set_close_response("cancel")
        result = ["cancel"]
        loop = GLib.MainLoop()
        def on_response(dlg, res):
            result[0] = dlg.choose_finish(res)
            loop.quit()
        dialog.choose(self.main_window, None, on_response)
        loop.run()
        return result[0] == "ok"

    def show_error_dialog(self, message):
        self._run_alert_dialog(_("Error"), str(message), [("ok", _("OK"), Adw.ResponseAppearance.SUGGESTED)], "ok", "ok")
        return True

    def show_entry_dialog(self, message, default=''):
        dialog = Adw.AlertDialog(heading=message)
        entry = Gtk.Entry()
        entry.set_text(default)
        dialog.set_extra_child(entry)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("ok", _("OK"))
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("ok")
        dialog.set_close_response("cancel")
        result = ["cancel"]
        loop = GLib.MainLoop()
        def on_response(dlg, res):
            result[0] = dlg.choose_finish(res)
            loop.quit()
        entry.connect("activate", lambda _: dialog.response("ok"))
        dialog.choose(self.main_window, None, on_response)
        loop.run()
        return entry.get_text() if result[0] == "ok" else None

    def revert_to_default_sources(self, widget):
        self._currently_applying_sources = True
        self.builder.get_object("source_code_switch").set_active(False)
        self.builder.get_object("debug_symbol_switch").set_active(False)

        for component in self.optional_components:
            component.selected = False
            component.widget.set_active(False)

        self._currently_applying_sources = False

        self.apply_official_sources()


    def enable_reload_button(self):
        if disable_refresh:
            global sources_changed
            sources_changed = True
            return
        self.status_stack.set_visible(True)
        self.status_stack.set_visible_child_name("page_update")

    def update_cache(self, widget):
        self.run_transaction(lambda client: client.update_cache(), self.on_cache_update_finished)

    def run_transaction(self, create, on_finished):
        self.status_stack.set_visible(True)
        self.status_stack.set_visible_child_name("page_progress")
        self.main_window.set_sensitive(False)
        try:
            transaction = create(aptkit.client.AptClient())
            transaction.connect("progress-changed", self.on_cache_update_progress)
            transaction.connect("error", self.on_cache_update_error)
            transaction.connect("finished", on_finished)
            transaction.run()
        except Exception as error:
            # e.g. the authentication dialog was dismissed
            print(error, file=sys.stderr)
            self.status_stack.set_visible_child_name("page_update")
            self.main_window.set_sensitive(True)

    def on_cache_update_progress(self, transaction, progress):
        self.builder.get_object("progressbar").set_fraction(progress / 100.0)

    def on_cache_update_error(self, transaction, error_code, error_details):
        self.status_stack.set_visible_child_name("page_error")
        self.builder.get_object("error_label").set_text(error_details)

    def on_cache_update_finished(self, transaction, exit_state):
        if exit_state != aptkit.enums.EXIT_FAILED:
            self.status_stack.set_visible(False)
        self.main_window.set_sensitive(True)
        self.builder.get_object("progressbar").set_fraction(0.0)

    def apply_official_sources(self, widget=None, gparam=None):
        # As long as the interface isn't fully loaded, don't save anything
        if not self._interface_loaded:
            return

        if self._currently_applying_sources:
            return


        # Check which components are selected
        selected_components = []
        for component in self.optional_components:
            if component.selected:
                selected_components.append(component.name)

        params = {
            "components": selected_components,
            "source": self.builder.get_object("source_code_switch").get_active(),
            "dbgsym": self.builder.get_object("debug_symbol_switch").get_active(),
        }
        if self.run_privileged("official", params) is None:
            # Show what is really on disk again
            GLib.idle_add(self.resync_official_sources)
            return

        self.enable_reload_button()

    def resync_official_sources(self):
        self._interface_loaded = False
        self.detect_official_sources()
        self._interface_loaded = True
        return GLib.SOURCE_REMOVE

    def generate_missing_sources(self):
        print ("Sources missing, generating default sources list!")
        params = {"components": [], "source": False, "dbgsym": False}
        if self.run_privileged("official", params) is not None:
            self.resync_official_sources()
            self.enable_reload_button()
        return GLib.SOURCE_REMOVE

    def detect_official_sources(self):
        # Detect source code and dbgsym repositories
        self.builder.get_object("source_code_switch").set_active(find_official_file("official-source-repositories") is not None)
        self.builder.get_object("debug_symbol_switch").set_active(find_official_file("official-dbgsym-repositories") is not None)

        official_file = find_official_file("official-package-repositories")
        lines = read_sources_lines(official_file) if official_file else []
        main_lines = [line for line in lines if self.config["detection"]["main_identifier"] in line]
        for component in self.optional_components:
            component.selected = any(component.name in line.split() for line in main_lines)
            component.widget.set_active(component.selected)

    def get_clipboard_text(self, source_type):
        display = Gdk.Display.get_default()
        if display is None:
            return None
        clipboard = display.get_clipboard()
        result = [None]
        loop = GLib.MainLoop()
        def on_read_finish(cb, res):
            try:
                result[0] = cb.read_text_finish(res)
            except Exception:
                result[0] = None
            loop.quit()
        clipboard.read_text_async(None, on_read_finish)
        loop.run()
        text = result[0]
        if text is not None and text.strip().startswith(source_type):
            return text
        return None

if __name__ == "__main__":

    os_codename = "unknown"
    with open("/etc/os-release") as f:
        config = dict(line.strip().split("=", 1) for line in f if "=" in line)
        os_codename = config['VERSION_CODENAME']
    config_dir = f"/usr/share/mythicos/mythicos-sources/{os_codename}"
    if not os.path.exists(config_dir):
        print ("OS codename: '%s'." % os_codename)
        if os.path.exists("/etc/linuxmint/info"):
            print ("Version of base-files: '%s'." % subprocess.getoutput("dpkg-query -f '${Version}' -W base-files"))
            print ("Your OS codename isn't a valid Linux Mint codename.")
        else:
            print ("This codename isn't currently supported.")
        print ("Please check your OS release information with \"cat /etc/os-release\" (identified as VERSION_CODENAME).")
        sys.exit(1)

    args = sys.argv[1:]
    if len(args) > 1 and args[0] == "add-apt-repository":
        ppa_line = next((arg for arg in args[1:] if not arg.startswith("-")), None)
        if not ppa_line:
            sys.exit(1)
        config_parser = configparser.RawConfigParser()
        config_parser.read("/usr/share/mythicos/mythicos-sources/%s/mythicos-sources.conf" % os_codename)
        codename = config_parser.get("general", "base_codename")
        use_ppas = config_parser.get("general", "use_ppas")
        if "-r" in args:
            remove_ppa_cli(ppa_line, codename, "-y" in args)
        else:
            add_ppa_cli(ppa_line, codename, "-y" in args, use_ppas)
    else:
        Application(os_codename).run(None)

    exit(1 if sources_changed else 0)
