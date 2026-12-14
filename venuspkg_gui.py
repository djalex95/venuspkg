#!/usr/bin/env python3
"""
venuspkg GUI - install, update and roll back packages on Venus OS devices.

    pythonw venuspkg_gui.py

Settings (devices, SSH key, packages) are kept in venuspkg.json next to
this file. All work is done by venuspkg.py; this is only the front end.

Login: by SSH key; if the device refuses the key, the GUI asks for the
password. Passwords stay in memory, or, if you tick the box, in the
Windows Credential Manager ("venuspkg:root@<host>"). "Install SSH key..."
puts the key on the device so the password is not needed any more.
"""

import os
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import venuspkg as vp


class Busy(Exception):
    pass


class App(tk.Tk):
    COLS = ("installed", "stored", "github", "local", "services")

    def __init__(self):
        super().__init__()
        self.title("venuspkg %s - Venus OS packages" % vp.__version__)
        self.geometry("980x640")
        self.minsize(760, 480)
        self.cfg = vp.load_config()
        self.q = queue.Queue()
        self.busy = False
        self.status = None          # last device_status()
        self.github = {}            # name -> list of tags (or error text)
        self.passwords = {}         # "user@host" -> password, this session only
        self._last_dev = None
        self._build()
        self.after(100, self._poll)
        self.refresh()

    # ----------------------------------------------------------- layout

    def _build(self):
        top = ttk.Frame(self, padding=(8, 8, 8, 0))
        top.pack(fill="x")
        ttk.Label(top, text="Device").pack(side="left")
        self.host = tk.StringVar(value=self.cfg["host"])
        self.host_box = ttk.Combobox(top, textvariable=self.host, width=22,
                                     values=self.cfg.get("hosts", []))
        self.host_box.pack(side="left", padx=4)
        self.host_box.bind("<Return>", lambda e: self.refresh())
        self.host_box.bind("<<ComboboxSelected>>", lambda e: self.refresh())
        ttk.Button(top, text="Connect / refresh", command=self.refresh).pack(side="left")
        ttk.Button(top, text="Find devices...", command=self.find_devices).pack(side="left", padx=4)
        ttk.Button(top, text="Install SSH key...", command=self.install_key).pack(side="left")
        ttk.Button(top, text="Settings...", command=self.settings).pack(side="left", padx=4)
        self.info = ttk.Label(top, text="", foreground="#555")
        self.info.pack(side="left", padx=12)

        mid = ttk.Frame(self, padding=8)
        mid.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(mid, columns=self.COLS, height=8, selectmode="browse")
        self.tree.heading("#0", text="Package")
        self.tree.column("#0", width=190)
        for c, w, t in (("installed", 80, "Installed"), ("stored", 80, "On device"),
                        ("github", 90, "GitHub"), ("local", 80, "Local"),
                        ("services", 260, "Services")):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w")
        self.tree.tag_configure("update", foreground="#b35c00")
        self.tree.tag_configure("down", foreground="#b00020")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<Double-1>", lambda e: self.install_github())

        btns = ttk.Frame(mid, padding=(8, 0, 0, 0))
        btns.pack(side="left", fill="y")
        self.buttons = []
        for text, cmd in (("Install / update from GitHub...", self.install_github),
                          ("Install local folder", self.install_folder),
                          ("Roll back...", self.roll_back),
                          (None, None),
                          ("Restart service", self.restart),
                          ("Show log", self.show_log),
                          ("Edit config...", self.edit_config),
                          (None, None),
                          ("Reinstall", self.reinstall),
                          ("Uninstall", self.uninstall),
                          (None, None),
                          ("Add package...", self.add_package)):
            if text is None:
                ttk.Separator(btns).pack(fill="x", pady=6)
                continue
            b = ttk.Button(btns, text=text, command=cmd)
            b.pack(fill="x", pady=2)
            self.buttons.append(b)

        bottom = ttk.Frame(self, padding=(8, 0, 8, 8))
        bottom.pack(fill="both", expand=True)
        self.out = ScrolledText(bottom, height=14, font=("Consolas", 9), wrap="word")
        self.out.pack(fill="both", expand=True)
        self.out.configure(state="disabled")
        self.state_line = ttk.Label(self, text="", anchor="w", padding=(8, 0, 8, 4))
        self.state_line.pack(fill="x")

    # ----------------------------------------------------------- helpers

    def log(self, text):
        self.q.put(("log", text))

    def _append(self, text):
        self.out.configure(state="normal")
        self.out.insert("end", text.rstrip() + "\n")
        self.out.see("end")
        self.out.configure(state="disabled")

    def device(self):
        host, user = self.host.get().strip(), self.cfg["user"]
        pw = self.passwords.get("%s@%s" % (user, host))
        if pw is None:
            pw = vp.load_password(user, host)
        self._last_dev = vp.Device(host, user, self.cfg["key"], password=pw)
        return self._last_dev

    def selected(self, need=True):
        sel = self.tree.selection()
        if not sel:
            if need:
                messagebox.showinfo("venuspkg", "Select a package first.", parent=self)
            return None
        return sel[0]

    def known(self, name):
        return self.cfg.get("packages", {}).get(name, {})

    def run(self, title, fn, then=None):
        """Run fn() in a worker thread; then(result) in the GUI thread."""
        if self.busy:
            messagebox.showinfo("venuspkg", "Still busy, please wait.", parent=self)
            return
        dev = self._last_dev
        self.busy = True
        for b in self.buttons:
            b.state(["disabled"])
        self.state_line.configure(text=title + " ...")
        self._append("> " + title)

        def work():
            try:
                res = fn()
                self.q.put(("done", (title, None, res, then)))
            except vp.AuthError as e:
                if dev is None:
                    self.q.put(("done", (title, e, None, None)))
                else:
                    self.q.put(("auth", (title, e, fn, then, dev)))
            except Exception as e:      # report everything, keep the GUI alive
                self.q.put(("done", (title, e, None, None)))
        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                if kind == "log":
                    self._append(data)
                elif kind == "auth":
                    self._login_failed(*data)
                elif kind == "done":
                    title, err, res, then = data
                    self.busy = False
                    for b in self.buttons:
                        b.state(["!disabled"])
                    if err:
                        self._append("ERROR: %s" % err)
                        self.state_line.configure(text=title + ": failed")
                    else:
                        self.state_line.configure(text=title + ": done")
                        if then:
                            then(res)
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _unbusy(self):
        self.busy = False
        for b in self.buttons:
            b.state(["!disabled"])

    def _login_failed(self, title, err, fn, then, dev):
        """Ask for the password and run the same action again. fn holds
        a reference to dev, so setting dev.password is enough."""
        self._unbusy()
        self._append("%s" % err)
        msg = ("Wrong password." if dev.password is not None else
               "The device did not accept the SSH key.")
        pw, remember = PasswordDialog(self, dev.user, dev.host, msg).result
        if pw is None:
            self.state_line.configure(text=title + ": login cancelled")
            return
        dev.password = pw
        self.passwords["%s@%s" % (dev.user, dev.host)] = pw
        if remember:
            try:
                vp.save_password(dev.user, dev.host, pw)
                self._append("password saved in the Windows Credential Manager")
            except Exception as e:
                self._append("could not save the password: %s" % e)
        self._last_dev = dev
        self.run(title, fn, then)

    def remember_host(self):
        h = self.host.get().strip()
        hosts = self.cfg.setdefault("hosts", [])
        if h and h not in hosts:
            hosts.insert(0, h)
            self.host_box.configure(values=hosts)
        self.cfg["host"] = h
        vp.save_config(self.cfg)

    # ----------------------------------------------------------- refresh

    def refresh(self, then=None):
        dev = self.device()
        packages = dict(self.cfg.get("packages", {}))

        def work():
            st = vp.device_status(dev)
            gh = {}
            for name, p in packages.items():
                if p.get("github"):
                    try:
                        gh[name] = vp.github_tags(p["github"])
                    except Exception as e:
                        gh[name] = "offline" if "urlopen" in str(e) else "?"
            return st, gh

        def done(res):
            self.status, self.github = res
            self.remember_host()
            self._fill()
            if then:
                then()
        self.run("Reading %s" % dev.host, work, done)

    def _fill(self):
        st = self.status or {"packages": {}}
        self.info.configure(text="Venus %s, %s, SetupHelper %s" % (
            st.get("venus") or "?", st.get("machine") or "?",
            st.get("setuphelper") or "not installed"))
        keep = self.selected(need=False)
        self.tree.delete(*self.tree.get_children())
        known = self.cfg.get("packages", {})
        for name in sorted(set(st["packages"]) | set(known), key=str.lower):
            d = st["packages"].get(name, {})
            tags = self.github.get(name)
            newest = tags[0] if isinstance(tags, list) and tags else (
                "no tags" if isinstance(tags, list) else (tags or ""))
            folder = vp.resolve(known.get(name, {}).get("folder", ""))
            local = vp.read_version(folder) if folder else ""
            svcs = ", ".join("%s: %s" % (k, v.split(" (")[0]) for k, v in d.get("services", {}).items())
            tag = ()
            installed = d.get("installed") or ""
            if any(not v.startswith("up") for v in d.get("services", {}).values()):
                tag = ("down",)
            elif isinstance(tags, list) and tags and installed and \
                    vp.version_key(tags[0]) > vp.version_key(installed):
                tag = ("update",)
            self.tree.insert("", "end", iid=name, text=name, tags=tag, values=(
                installed or "-", d.get("stored") or "-", newest, local, svcs))
        if keep and self.tree.exists(keep):
            self.tree.selection_set(keep)

    # ----------------------------------------------------------- actions

    def install_github(self):
        name = self.selected()
        if not name:
            return
        repo = self.known(name).get("github")
        if not repo:
            messagebox.showinfo("venuspkg", "%s has no GitHub repository configured.\n"
                                "Use 'Add package...' to set one." % name, parent=self)
            return
        tags = self.github.get(name)
        if not isinstance(tags, list) or not tags:
            messagebox.showinfo("venuspkg", "No version tags found for %s (%s)." % (repo, tags),
                                parent=self)
            return
        ref = Choice(self, "Install %s" % name, "Version from github.com/%s:" % repo,
                     tags, extra="main").result
        if ref:
            dev = self.device()
            self.run("Installing %s %s on %s" % (name, ref, dev.host),
                     lambda: vp.deploy_github(dev, repo, name, ref, log=self.log,
                                              keep_backups=self.cfg.get("keep_backups", 5)),
                     lambda r: self.refresh())

    def install_folder(self):
        name = self.selected(need=False)
        folder = vp.resolve(self.known(name).get("folder", "")) if name else ""
        if not folder or not os.path.isdir(folder):
            folder = filedialog.askdirectory(parent=self, title="Package folder")
            if not folder:
                return
            name = os.path.basename(folder)
        version = vp.read_version(folder)
        if not messagebox.askyesno("venuspkg", "Install %s %s from\n%s\non %s?"
                                   % (name, version, folder, self.host.get()), parent=self):
            return
        dev = self.device()
        self.run("Installing %s %s (local) on %s" % (name, version, dev.host),
                 lambda: vp.deploy_folder(dev, folder, name, log=self.log,
                                          keep_backups=self.cfg.get("keep_backups", 5)),
                 lambda r: self.refresh())

    def roll_back(self):
        name = self.selected()
        if not name:
            return
        backups = (self.status or {}).get("packages", {}).get(name, {}).get("backups", [])
        if not backups:
            messagebox.showinfo("venuspkg", "No backups of %s on this device." % name, parent=self)
            return
        b = Choice(self, "Roll back %s" % name,
                   "Restore which backup? The current version is kept as a backup.",
                   backups).result
        if b:
            dev = self.device()
            self.run("Rolling back %s to %s" % (name, b),
                     lambda: vp.rollback(dev, name, b, log=self.log),
                     lambda r: self.refresh())

    def restart(self):
        name = self.selected()
        if name:
            dev = self.device()
            self.run("Restarting %s" % name, lambda: vp.restart(dev, name, log=self.log),
                     lambda r: self.refresh())

    def show_log(self):
        name = self.selected()
        if name:
            dev = self.device()
            self.run("Reading log of %s" % name, lambda: vp.service_log(dev, name, 200),
                     lambda text: TextWindow(self, "Log %s on %s" % (name, dev.host), text))

    def edit_config(self):
        name = self.selected()
        if not name:
            return
        dev = self.device()

        def opened(text):
            if not text.strip():
                messagebox.showinfo("venuspkg", "%s has no config on this device "
                                    "(/data/setupOptions/%s/config)." % (name, name), parent=self)
                return

            def save(new):
                self.run("Saving config of %s" % name,
                         lambda: (vp.write_config_file(dev, name, new),
                                  vp.restart(dev, name, log=self.log)),
                         lambda r: self.refresh())
            TextWindow(self, "Config %s on %s" % (name, dev.host), text, on_save=save)
        self.run("Reading config of %s" % name, lambda: vp.read_config_file(dev, name), opened)

    def reinstall(self):
        name = self.selected()
        if name:
            dev = self.device()
            self.run("Running setup install of %s" % name,
                     lambda: vp.setup(dev, name, "install", log=self.log),
                     lambda r: self.refresh())

    def uninstall(self):
        name = self.selected()
        if not name or not messagebox.askyesno(
                "venuspkg", "Uninstall %s on %s?\n\nThe service is removed. The files in "
                "/data/%s and the configuration stay." % (name, self.host.get(), name),
                parent=self):
            return
        dev = self.device()
        self.run("Uninstalling %s" % name, lambda: vp.setup(dev, name, "uninstall", log=self.log),
                 lambda r: self.refresh())

    def add_package(self):
        name = self.selected(need=False) or ""
        PackageDialog(self, name, self.known(name))

    def find_devices(self):
        user, key = self.cfg["user"], self.cfg["key"]

        def work():
            self.log("scanning the local /24 network for SSH ...")
            found = []
            for h in vp.scan():
                v = vp.identify(h, user, key)
                self.log("  %-16s %s" % (h, v or "SSH, not Venus or key refused"))
                if v:
                    found.append(h)
            return found

        def done(found):
            if not found:
                self._append("no Venus device found")
                return
            for h in found:
                if h not in self.cfg.setdefault("hosts", []):
                    self.cfg["hosts"].append(h)
            self.host_box.configure(values=self.cfg["hosts"])
            vp.save_config(self.cfg)
            self._append("found: %s (in the device list now)" % ", ".join(found))
        self.run("Searching devices", work, done)

    def install_key(self):
        dev = self.device()
        key = vp.resolve(self.cfg["key"])
        what = ("The key %s is put into /data/home/root/.ssh/authorized_keys on %s "
                % (key, dev.host)) + ("" if os.path.exists(key) else
                                      "(it does not exist yet and is created first, without passphrase) ")
        if not messagebox.askyesno("venuspkg", what + "so that later logins need no password.\n\n"
                                   "Log in with the password for this?", parent=self):
            return
        if dev.password is None:
            pw, remember = PasswordDialog(self, dev.user, dev.host, "", allow_remember=False).result
            if pw is None:
                return
            dev.password = pw
            self.passwords["%s@%s" % (dev.user, dev.host)] = pw
        self.run("Installing SSH key on %s" % dev.host,
                 lambda: vp.install_key(dev, self.cfg["key"], log=self.log))

    def settings(self):
        SettingsDialog(self)


# --------------------------------------------------------------- dialogs

class Dialog(tk.Toplevel):
    def __init__(self, parent, title):
        super().__init__(parent)
        self.title(title)
        self.transient(parent)
        self.resizable(False, False)
        self.body = ttk.Frame(self, padding=10)
        self.body.pack(fill="both", expand=True)
        self.bind("<Escape>", lambda e: self.destroy())

    def buttons(self, ok_text, ok):
        f = ttk.Frame(self, padding=(10, 0, 10, 10))
        f.pack(fill="x")
        ttk.Button(f, text="Cancel", command=self.destroy).pack(side="right")
        ttk.Button(f, text=ok_text, command=ok).pack(side="right", padx=6)
        self.bind("<Return>", lambda e: ok())

    def modal(self):
        self.grab_set()
        self.wait_window()


class Choice(Dialog):
    def __init__(self, parent, title, prompt, items, extra=None):
        super().__init__(parent, title)
        self.result = None
        ttk.Label(self.body, text=prompt).pack(anchor="w")
        self.lb = tk.Listbox(self.body, height=min(12, len(items) + 1), width=44)
        for i in items:
            self.lb.insert("end", i)
        if extra:
            self.lb.insert("end", extra)
        self.lb.selection_set(0)
        self.lb.pack(fill="both", pady=6)
        self.lb.bind("<Double-1>", lambda e: self.ok())
        self.buttons("OK", self.ok)
        self.modal()

    def ok(self):
        sel = self.lb.curselection()
        if sel:
            self.result = self.lb.get(sel[0])
        self.destroy()


class TextWindow(tk.Toplevel):
    def __init__(self, parent, title, text, on_save=None):
        super().__init__(parent)
        self.title(title)
        self.geometry("860x520")
        self.on_save = on_save
        self.text = ScrolledText(self, font=("Consolas", 9), wrap="none" if not on_save else "word")
        self.text.pack(fill="both", expand=True)
        self.text.insert("1.0", text)
        if on_save:
            f = ttk.Frame(self, padding=6)
            f.pack(fill="x")
            ttk.Label(f, text="Saving restarts the service.").pack(side="left")
            ttk.Button(f, text="Cancel", command=self.destroy).pack(side="right")
            ttk.Button(f, text="Save to device", command=self.save).pack(side="right", padx=6)
        else:
            self.text.see("end")
            self.text.configure(state="disabled")

    def save(self):
        self.on_save(self.text.get("1.0", "end-1c"))
        self.destroy()


class PackageDialog(Dialog):
    def __init__(self, app, name, known):
        super().__init__(app, "Package")
        self.app = app
        self.vars = {}
        for row, (key, label, val) in enumerate((
                ("name", "Package name (= folder in /data)", name),
                ("github", "GitHub repository (user/repo)", known.get("github", "")),
                ("folder", "Local folder (optional)", known.get("folder", "")))):
            ttk.Label(self.body, text=label).grid(row=row, column=0, sticky="w", pady=2)
            v = tk.StringVar(value=val)
            ttk.Entry(self.body, textvariable=v, width=46).grid(row=row, column=1, pady=2)
            self.vars[key] = v
        ttk.Button(self.body, text="...", width=3, command=self.browse).grid(row=2, column=2)
        ttk.Label(self.body, foreground="#555", text=(
            "The GitHub repository must hold the package files at its root "
            "(version, setup, services/)\nand have version tags like v1.0.")).grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.buttons("Save", self.ok)
        self.modal()

    def browse(self):
        d = filedialog.askdirectory(parent=self)
        if d:
            self.vars["folder"].set(d)
            if not self.vars["name"].get():
                self.vars["name"].set(os.path.basename(d))

    def ok(self):
        name = self.vars["name"].get().strip()
        if not name:
            return
        self.app.cfg.setdefault("packages", {})[name] = {
            k: self.vars[k].get().strip() for k in ("github", "folder") if self.vars[k].get().strip()}
        vp.save_config(self.app.cfg)
        self.destroy()
        self.app.refresh()


class PasswordDialog(Dialog):
    def __init__(self, parent, user, host, message, allow_remember=True):
        super().__init__(parent, "Login %s@%s" % (user, host))
        self.result = (None, False)
        if message:
            ttk.Label(self.body, text=message, foreground="#b00020").pack(anchor="w")
        ttk.Label(self.body, text="Password for %s@%s:" % (user, host)).pack(anchor="w", pady=(4, 0))
        self.pw = tk.StringVar()
        e = ttk.Entry(self.body, textvariable=self.pw, show="\u2022", width=36)
        e.pack(fill="x", pady=4)
        e.focus_set()
        self.remember = tk.BooleanVar(value=False)
        if allow_remember and vp.password_store_available():
            ttk.Checkbutton(self.body, variable=self.remember,
                            text="Remember (Windows Credential Manager)").pack(anchor="w")
        ttk.Label(self.body, foreground="#555", text=(
            "Venus OS: set the root password under Settings > General\n"
            "(Access level 'Superuser'), SSH on LAN must be on.")).pack(anchor="w", pady=(6, 0))
        self.buttons("Log in", self.ok)
        self.modal()

    def ok(self):
        self.result = (self.pw.get(), self.remember.get())
        self.destroy()


class SettingsDialog(Dialog):
    def __init__(self, app):
        super().__init__(app, "Settings")
        self.app = app
        self.vars = {}
        for row, (key, label) in enumerate((("user", "SSH user"), ("key", "SSH key file"),
                                            ("keep_backups", "Backups to keep per package"))):
            ttk.Label(self.body, text=label).grid(row=row, column=0, sticky="w", pady=2)
            v = tk.StringVar(value=str(app.cfg.get(key, "")))
            ttk.Entry(self.body, textvariable=v, width=50).grid(row=row, column=1, pady=2)
            self.vars[key] = v
        ttk.Button(self.body, text="...", width=3, command=self.browse).grid(row=1, column=2)
        ttk.Label(self.body, foreground="#555", text=(
            "Login tries the key first; if the device refuses it, venuspkg asks for the\n"
            "password. 'Install SSH key...' puts the key on the device (survives updates).")).grid(
            row=3, column=0, columnspan=3, sticky="w", pady=(6, 0))
        host = app.host.get().strip()
        ttk.Button(self.body, text="Forget saved password for %s" % (host or "this device"),
                   command=lambda: self.forget(host)).grid(row=4, column=0, columnspan=2,
                                                          sticky="w", pady=(8, 0))
        self.buttons("Save", self.ok)
        self.modal()

    def forget(self, host):
        user = self.app.cfg["user"]
        vp.delete_password(user, host)
        self.app.passwords.pop("%s@%s" % (user, host), None)
        messagebox.showinfo("venuspkg", "Password for %s@%s forgotten." % (user, host), parent=self)

    def browse(self):
        f = filedialog.askopenfilename(parent=self, initialdir=os.path.expanduser("~/.ssh"))
        if f:
            self.vars["key"].set(f)

    def ok(self):
        self.app.cfg["user"] = self.vars["user"].get().strip() or "root"
        self.app.cfg["key"] = self.vars["key"].get().strip()
        try:
            self.app.cfg["keep_backups"] = max(1, int(self.vars["keep_backups"].get()))
        except ValueError:
            pass
        vp.save_config(self.app.cfg)
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
