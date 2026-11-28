"""Terminal demo for versioned template releases.

Run with:

    python examples/template_releases_demo.py
"""

from hashlib import sha256

from jinja2 import DictLoader
from jinja2 import Environment


def digest(source):
    return sha256(source.encode("utf-8")).hexdigest()


def manifest(mapping):
    return {name: digest(source) for name, source in mapping.items()}


mapping = {
    "digest.html": "Digest for {{ user }}\n{% include 'items.html' %}",
    "items.html": "items: v1\n",
}

env = Environment(loader=DictLoader(mapping), releases_enabled=True)

print("1. before the first publish, name lookups fail:")
try:
    env.get_template("digest.html")
except Exception as error:
    print(f"   {type(error).__name__}: {error}")

print()
print("2. publish version 1 and start streaming it:")
env.publish("2026-11-28.1", manifest(mapping))
stream = env.get_template("digest.html").generate(user="Ada")
print(f"   first chunk: {next(stream)!r}")

print()
print("3. publish version 2 while the version 1 stream is paused:")
for name in ("digest.html", "items.html"):
    mapping[name] = mapping[name].replace("v1", "v2")
mapping["digest.html"] = "Digest for {{ user }}\n{% include 'items.html' %}"
env.publish("2026-11-28.2", manifest(mapping))
print(f"   new lookup renders: {env.get_template('digest.html').render(user='Ada')!r}")

print()
print("4. resume the paused version 1 stream:")
print(f"   remaining chunks: {list(stream)!r}")
print("   it kept using the version 1 snapshot of items.html")

print()
print("5. a failed publish leaves the active release in place:")
try:
    env.publish("2026-11-28.3", {"digest.html": digest("not the source")})
except Exception as error:
    print(f"   {type(error).__name__}")
print(f"   active release: {env.active_release.version}")
print(f"   used versions: {sorted(env.used_release_versions)}")

print()
print("6. replace the loader sources entirely; version 2 is unaffected:")
mapping.clear()
print(f"   loader now has {sorted(env.loader.list_templates())!r}, but the")
rendered = env.get_template("digest.html").render(user="Ada")
print(f"   active release still renders: {rendered!r}")
