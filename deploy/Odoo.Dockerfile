# syntax=docker/dockerfile:1.7

# MakersBrain release image: the official Odoo 19 image with this repository's
# addons baked in. The control-plane driver runs it read-only with
#   --addons-path=/opt/makersbrain/addons,/usr/lib/python3/dist-packages/odoo/addons
#
# The addons do not go under /mnt/extra-addons: the official image declares
# that path a volume, so every container would get its own anonymous copy.
#
# dependencies/python-requirements.lock is empty. When it gains an entry, add
# the hash-checked install from dependencies/wheelhouse here.
FROM odoo:19@sha256:94a4f480b8039dc9ca2bca9e77e59f97d3311f66e2aad663cf2670be9c66d4ea

COPY addons /opt/makersbrain/addons

ARG SOURCE_COMMIT=""
LABEL org.opencontainers.image.source="https://github.com/MakersBrain/mb-odoo-addons" \
      org.opencontainers.image.revision="${SOURCE_COMMIT}" \
      org.opencontainers.image.title="mb-odoo" \
      org.opencontainers.image.description="Official Odoo 19 with the MakersBrain addons" \
      org.opencontainers.image.licenses="AGPL-3.0-only"
