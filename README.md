# mythicos-sources

This is a software configuration tool, mythicos-sources, allows the user to adjust sofware repositories, select a mirror, include PPAs and do package management tasks.

## Build
Get source code
```
git clone https://github.com/Studio-Hastag/mythicos-sources
cd mythicos-sources
```
Build
```
dpkg-buildpackage --no-sign
```
Install
```
cd ..
sudo dpkg -i mythicos-sources*.deb
```


## Translations
Translations live in `po/mythicos-sources-<lang>.po` (20 languages: ar, bn, de, es, fa, fr, hi, id, it, ja, ko, nl, pl, pt_BR, ru, th, tr, uk, vi, zh_CN).
The `.mo` files are compiled by `debian/rules` during the build and installed in `/usr/share/mythicos/locale`.
Run `./makepot` to regenerate the `.pot` and merge new strings into every `.po`.

## Privileges
The interface (main window, PPA browser, foreign packages) runs as the normal user.
Changes to `/etc/apt` (and the cleanup of the package lists) are made by
`/usr/lib/mythicos/mythicos-sources/helper`, run through `pkexec` with the polkit action
`com.mythicos.mythicos-sources.helper`. The helper only accepts a fixed list of validated actions.
Cache updates and package installation or removal are done by `aptkit`, which has its own authorization.
