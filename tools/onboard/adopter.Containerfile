# A clean machine for adopter_test.py (harmonic-forge#1534). Nothing here installs forge:
# the README's own commands do that. The checkout is mounted at /src, read-only.
FROM docker.io/library/ubuntu:24.04 AS plain
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends git python3 ca-certificates gh

# With systemd as PID 1, so the sleep inhibitor can work.
FROM plain AS systemd
RUN DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends systemd dbus polkitd
CMD ["/lib/systemd/systemd"]
