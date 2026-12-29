import re

_versionstring = "1.2.135"
openwebrx_version = "v{0}".format(_versionstring)


def parseVersion(text):
    match = re.search(r"\d+(\.\d+)*", text)
    return tuple(int(n) for n in match.group(0).split(".")) if match else ()
