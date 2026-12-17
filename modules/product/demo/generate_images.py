#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Generate the demo product images with OpenAI's image model (gpt-image-2.6-flare).

One-off dev tool. It writes straight into ``demo/images/`` using the exact
filenames the demo YAML references, so a run is a drop-in set — no renaming.

Every demo product is generated as a **cutout on a transparent background** (PNG
with alpha), so it sits cleanly on any POS tile / storefront card regardless of the
tile's colour. Services are represented by a clean icon-like object cutout too (a
headset for IT consulting, a drill for installation, …). Transparency requires PNG,
so every file is ``.png``.

Usage:
    export OPENAI_API_KEY=sk-...
    pip install "openai>=1.0"

    # Generate only the files that don't exist yet (safe default):
    python3 fullfinity/modules/product/demo/generate_images.py

    # Regenerate everything (overwrites existing — costs one image each):
    python3 fullfinity/modules/product/demo/generate_images.py --force

    # Only specific files:
    python3 fullfinity/modules/product/demo/generate_images.py --only product_bottle.png,product_mount_dual.png

    # Tune model params:
    python3 .../generate_images.py --quality medium --size 1024x1024
"""

import argparse
import base64
import os
import sys
import time

# Most images land next to this script, in ./images/ — the path the product demo YAML uses.
# A few Products live in OTHER modules' demo files (kits in mrp, the service in
# project_invoicing); their images go in that module's own demo/images/ so the loader resolves
# them relative to that YAML. An entry may pass its own dest dir as a 3rd tuple element.
IMAGES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "images")
_MODULES_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_ENTERPRISE_DIR = os.path.join(os.path.dirname(_MODULES_DIR), "enterprise")
MRP_IMAGES = os.path.join(_MODULES_DIR, "mrp", "demo", "images")
PROJECT_INVOICING_IMAGES = os.path.join(_MODULES_DIR, "project_invoicing", "demo", "images")
RENTAL_IMAGES = os.path.join(_MODULES_DIR, "rental", "demo", "images")
MAINTENANCE_IMAGES = os.path.join(_MODULES_DIR, "maintenance", "demo", "images")
FLEET_IMAGES = os.path.join(_MODULES_DIR, "fleet", "demo", "images")
SUBSCRIPTIONS_IMAGES = os.path.join(_ENTERPRISE_DIR, "subscriptions", "demo", "images")
INVENTORY_IMAGES = os.path.join(_MODULES_DIR, "inventory", "demo", "images")
REPAIR_IMAGES = os.path.join(_MODULES_DIR, "repair", "demo", "images")
ELEARNING_ECOMMERCE_IMAGES = os.path.join(_MODULES_DIR, "elearning_ecommerce", "demo", "images")
EVENTS_ECOMMERCE_IMAGES = os.path.join(_MODULES_DIR, "events_ecommerce", "demo", "images")
MRP_PLM_IMAGES = os.path.join(_ENTERPRISE_DIR, "mrp_plm", "demo", "images")

# Object products: a clean cutout on a TRANSPARENT background (no backdrop/surface/shadow), so
# the tile's own background shows through. Entries using STYLE are generated with
# background="transparent" (PNG). The whole catalogue reads as one consistent shoot.
STYLE = (
    "professional e-commerce catalogue product shot, a single product presented as a clean "
    "cutout fully isolated on a transparent background — no backdrop, no surface, no props, "
    "no shadow — soft even studio lighting, sharp focus, high detail, photorealistic, centred, "
    "no text, no watermark, no logo, square composition"
)

# filename -> (subject prompt, STYLE[, dest_dir])
# Every entry is a transparent PNG cutout. Variants of the same product share wording and vary
# ONLY the finish/colour so the pair looks like the same item in two options.
MANIFEST = {
    # ── Office furniture ─────────────────────────────────────────────
    "product_desk.png": (
        "a height-adjustable sit-stand standing desk with a natural bamboo wood top "
        "and a black powder-coated steel frame, dual-motor legs, cable tray, "
        "three-quarter view",
        STYLE,
    ),
    "product_desk_walnut.png": (
        "a height-adjustable sit-stand standing desk with a rich dark walnut wood top "
        "and a black powder-coated steel frame, dual-motor legs, cable tray, "
        "three-quarter view",
        STYLE,
    ),
    "product_chair.png": (
        "a modern ergonomic office chair with a black full-mesh back and seat, "
        "adjustable headrest, 4D armrests, five-star base on castors, three-quarter view",
        STYLE,
    ),
    "product_chair_fabric.png": (
        "a modern ergonomic office chair with grey woven fabric upholstery on the seat "
        "and back, adjustable headrest, 4D armrests, five-star base on castors, "
        "three-quarter view",
        STYLE,
    ),
    "product_whiteboard.png": (
        "a wall-mounted clear tempered glass whiteboard / glass dry-erase board with "
        "polished edges and brushed-aluminium standoff mounts, front view",
        STYLE,
    ),
    "product_mount.png": (
        "a single-monitor gas-spring desk mount arm in black aluminium with a C-clamp "
        "base and VESA plate, no monitor attached, studio product shot, angled view",
        STYLE,
    ),
    "product_mount_dual.png": (
        "a dual-monitor gas-spring desk mount arm in black aluminium with two VESA "
        "plates on a single stand and a C-clamp base, no monitors attached, studio "
        "product shot, angled view",
        STYLE,
    ),
    # ── Electronics ──────────────────────────────────────────────────
    "product_laptop.png": (
        "a modern slim 15-inch ultrabook laptop in silver aluminium, open at roughly "
        "110 degrees showing a clean minimal desktop wallpaper, three-quarter view",
        STYLE,
    ),
    "product_monitor.png": (
        "a 27-inch 4K computer monitor on a slim stand with very thin bezels, screen "
        "on showing a soft abstract gradient wallpaper, front three-quarter view",
        STYLE,
    ),
    "product_keyboard.png": (
        "a compact wireless mechanical keyboard with dark grey PBT keycaps and a "
        "low-profile aluminium frame, top-down angled view",
        STYLE,
    ),
    "product_mouse.png": (
        "a wireless ergonomic precision computer mouse in matte dark grey, "
        "three-quarter angled view",
        STYLE,
    ),
    "product_cable.png": (
        "a braided USB-C to USB-C charging cable in dark grey, neatly coiled into a "
        "loop with the connectors visible",
        STYLE,
    ),
    "product_docking.png": (
        "a USB-C docking station hub in brushed aluminium with multiple ports "
        "(HDMI, USB-A, USB-C, ethernet, SD) along the edge, three-quarter view",
        STYLE,
    ),
    "product_charger.png": (
        "a black circular Qi wireless charging pad with a matte finish and a subtle "
        "LED indicator ring, a USB-C cable coiled beside it, slightly angled flat-lay",
        STYLE,
    ),
    "product_charger_white.png": (
        "a white circular Qi wireless charging pad with a matte finish and a subtle "
        "LED indicator ring, a USB-C cable coiled beside it, slightly angled flat-lay",
        STYLE,
    ),
    # ── Consumables / office supplies ────────────────────────────────
    "product_paper.png": (
        "a shrink-wrapped ream of A4 white copy paper, plain packaging, standing "
        "upright, centred",
        STYLE,
    ),
    "product_pen.png": (
        "a set of black fine-liner pens fanned out in a neat row, plain barrels, centred",
        STYLE,
    ),
    "product_toner.png": (
        "a black laser-printer toner cartridge, moulded plastic with a protective "
        "handle strip, three-quarter view",
        STYLE,
    ),
    "product_box.png": (
        "a large heavy-duty double-wall corrugated cardboard shipping box, brown kraft, "
        "closed and taped, three-quarter view",
        STYLE,
    ),
    # ── Safety ───────────────────────────────────────────────────────
    "product_firstaid.png": (
        "a workplace first-aid kit in a durable green hard case with a white medical "
        "cross on the lid, closed, front view",
        STYLE,
    ),
    "product_safetyglass.png": (
        "a pair of clear protective safety glasses with wraparound lenses and grey "
        "temple arms, three-quarter view",
        STYLE,
    ),
    # ── Lifestyle bottle ─────────────────────────────────────────────
    "product_bottle.png": (
        "a 750ml double-wall insulated stainless-steel water bottle in matte teal with "
        "a sport cap, standing upright, centred",
        STYLE,
    ),
    # ── Kits in mrp/demo/demo_mrp_manufacturing.yaml (sellable bundles) ──
    "product_workstation_kit.png": (
        "a complete office workstation bundle grouped together — a bamboo-top sit-stand desk, "
        "a black mesh ergonomic chair, and a glass whiteboard",
        STYLE,
        MRP_IMAGES,
    ),
    "product_it_desk_kit.png": (
        "an IT desk setup bundle grouped together — an open ultrabook laptop, a 4K monitor, "
        "a wireless keyboard and a wireless mouse",
        STYLE,
        MRP_IMAGES,
    ),
    # ── In-house manufactured desk + its raw materials (mrp) ─────────────
    # The Executive Standing Desk is built on the shop floor from the three raw components
    # below; each is a purchased part, so it's shot as a bare component, not a finished desk.
    "product_exec_desk.png": (
        "a premium executive height-adjustable sit-stand standing desk with a solid oak wood "
        "top and a black powder-coated steel frame, dual-motor legs, integrated cable "
        "management, three-quarter view",
        STYLE,
        MRP_IMAGES,
    ),
    "product_oak_top.png": (
        "a single rectangular solid oak desk tabletop panel with a smooth sanded natural "
        "finish and softly rounded corners, no legs or frame attached, shown flat at a "
        "three-quarter angle",
        STYLE,
        MRP_IMAGES,
    ),
    "product_steel_frame.png": (
        "a height-adjustable sit-stand desk steel leg frame in black powder-coated steel with "
        "dual-motor telescopic legs, levelling feet and a cross support beam, NO tabletop "
        "attached, three-quarter view",
        STYLE,
        MRP_IMAGES,
    ),
    "product_desk_hardware.png": (
        "a neat flat-lay set of desk assembly hardware — hex bolts, machine screws, a folded "
        "allen / hex key, and small black metal mounting brackets — arranged in a tidy row",
        STYLE,
        MRP_IMAGES,
    ),
    "product_hardwax_oil.png": (
        "a small 250 ml round metal tin of hardwax wood-finishing oil with a pressed lid, "
        "plain unlabelled matte silver can, a few drops of amber oil on a wooden stirrer "
        "beside it, three-quarter view",
        STYLE,
        MRP_IMAGES,
    ),
    # ── Kit in inventory/demo (the Apex desk + Nimbus chair sold as one line) ──
    "product_desk_bundle.png": (
        "a sit-stand standing desk with a natural bamboo wood top and a black powder-coated "
        "steel frame, with a black full-mesh ergonomic office chair placed in front of it — "
        "the two shown together as one bundle, three-quarter view",
        STYLE,
        INVENTORY_IMAGES,
    ),
    # ── Manufactured product in mrp_plm/demo ──
    "product_monitor_riser.png": (
        "a desktop monitor riser stand with a solid natural oak top shelf on two black "
        "powder-coated steel legs, open space underneath for a keyboard, no monitor on it, "
        "three-quarter view",
        STYLE,
        MRP_PLM_IMAGES,
    ),
    # ── Spare part in repair/demo ──
    "product_desk_lift_column.png": (
        "a single replacement lift column leg for a sit-stand desk — a black powder-coated "
        "steel telescoping column with three nested sections, a motor housing at the top and "
        "a flat mounting plate, standing upright, no desk attached, three-quarter view",
        STYLE,
        REPAIR_IMAGES,
    ),
    # ── Course access in elearning_ecommerce/demo — an emblem, like the services ──
    "product_course_access.png": (
        "an open silver laptop whose screen shows a video lesson with a large play button, "
        "a black graduation mortarboard cap resting beside it — the emblem of online course "
        "access — three-quarter view",
        STYLE,
        ELEARNING_ECOMMERCE_IMAGES,
    ),
    # ── Event ticket in events_ecommerce/demo — an emblem ──
    "product_event_ticket.png": (
        "a conference admission pass — a blank white event badge card in a clear plastic "
        "holder on a navy lanyard, beside a printed paper ticket with a perforated tear-off "
        "stub, no legible text — the emblem of an event ticket, angled flat-lay",
        STYLE,
        EVENTS_ECOMMERCE_IMAGES,
    ),
    # ── Services — a clean representative object cutout, like everything else ────
    "product_support.png": (
        "a professional black over-ear headset with a boom microphone — the emblem of IT "
        "support and consulting — three-quarter view",
        STYLE,
    ),
    "product_installation.png": (
        "a cordless power drill in yellow and black — the emblem of an assembly and "
        "installation service — three-quarter view",
        STYLE,
    ),
    "product_consulting_tm.png": (
        "a professional clipboard holding a project-plan document with a pen resting on it "
        "— the emblem of time-and-materials consulting — three-quarter view",
        STYLE,
        PROJECT_INVOICING_IMAGES,
    ),
    # ── Rental gear (rental/demo/demo_rental.yaml) — hire equipment ───────
    "product_rental_drill.png": (
        "an 18-volt brushless cordless power drill with a battery pack fitted, a second "
        "spare battery, a charger and a set of drill bits arranged neatly beside it, "
        "three-quarter view",
        STYLE,
        RENTAL_IMAGES,
    ),
    "product_rental_camera.png": (
        "a professional full-frame DSLR camera body with a 24-70mm zoom lens attached, "
        "resting beside a rugged black hard carry case, spare battery and memory card, "
        "three-quarter view",
        STYLE,
        RENTAL_IMAGES,
    ),
    "product_rental_pa.png": (
        "a professional PA sound system — a pair of large active loudspeakers on tripod "
        "stands with a compact audio mixer in front, live-event gear, three-quarter view",
        STYLE,
        RENTAL_IMAGES,
    ),
    "product_rental_marquee.png": (
        "a white heavy-duty event party marquee tent with a peaked roof and clear side "
        "walls, free-standing, three-quarter view",
        STYLE,
        RENTAL_IMAGES,
    ),
    "product_rental_scaffold.png": (
        "a mobile aluminium scaffold tower with a working platform, guard rails, "
        "diagonal braces, outrigger stabilisers and lockable castor wheels, "
        "three-quarter view",
        STYLE,
        RENTAL_IMAGES,
    ),
    # ── Subscription plans (enterprise/subscriptions/demo) — SaaS, shown as a
    #    tiered membership card emblem; the pair varies ONLY the finish/tier. ──
    "product_saas_pro.png": (
        "a single glossy subscription membership card in brushed silver with a subtle "
        "embossed cloud emblem and a soft blue accent stripe — the emblem of a per-seat "
        "software plan — angled three-quarter view",
        STYLE,
        SUBSCRIPTIONS_IMAGES,
    ),
    "product_saas_enterprise.png": (
        "a single premium subscription membership card in graphite-black with a subtle "
        "embossed cloud emblem and a gold accent stripe — the emblem of a top-tier annual "
        "enterprise software plan — angled three-quarter view",
        STYLE,
        SUBSCRIPTIONS_IMAGES,
    ),
    # ── Maintenance equipment / assets (maintenance/demo) — asset photos ──
    "equipment_cnc.png": (
        "an industrial CNC vertical milling machine, a large enclosed metal-working "
        "machine tool with a control panel and safety window on the front, factory "
        "shop-floor equipment, three-quarter view",
        STYLE,
        MAINTENANCE_IMAGES,
    ),
    "equipment_ahu.png": (
        "a rooftop commercial HVAC air handling unit — a large grey galvanised-steel "
        "boxy ventilation unit with access panels, a fan cowl and ducting connections, "
        "three-quarter view",
        STYLE,
        MAINTENANCE_IMAGES,
    ),
    "equipment_van.png": (
        "a white medium panel delivery van, plain unbranded, clean commercial fleet "
        "vehicle, three-quarter front view",
        STYLE,
        MAINTENANCE_IMAGES,
    ),
    "equipment_forklift.png": (
        "a warehouse counterbalance forklift truck in industrial yellow with black "
        "twin lifting forks and an overhead operator guard cage, three-quarter view",
        STYLE,
        MAINTENANCE_IMAGES,
    ),
    # ── Fleet vehicles (fleet/demo/demo_fleet.yaml) — vehicle photos ──
    # One file per distinct model+colour; records that share a model/colour share the
    # file (the two white Transit vans reuse vehicle_transit_white.png).
    "vehicle_transit_white.png": (
        "a white medium panel delivery van, a Ford-Transit-style commercial cargo van, "
        "plain unbranded bodywork, clean modern fleet vehicle, three-quarter front view",
        STYLE,
        FLEET_IMAGES,
    ),
    "vehicle_transit_grey.png": (
        "a grey medium panel delivery van, a Ford-Transit-style commercial cargo van, "
        "plain unbranded bodywork, clean modern fleet vehicle, three-quarter front view",
        STYLE,
        FLEET_IMAGES,
    ),
    "vehicle_corolla_silver.png": (
        "a silver compact four-door saloon car, a modern Toyota-Corolla-style sedan, "
        "plain unbranded, clean company car, three-quarter front view",
        STYLE,
        FLEET_IMAGES,
    ),
    "vehicle_leaf_blue.png": (
        "a blue compact five-door electric hatchback car, a modern Nissan-Leaf-style EV "
        "with a charging port, plain unbranded, three-quarter front view",
        STYLE,
        FLEET_IMAGES,
    ),
    "vehicle_truck_red.png": (
        "a red heavy articulated lorry tractor unit, a modern Volvo-FH-style long-haul "
        "semi truck cab, plain unbranded, three-quarter front view",
        STYLE,
        FLEET_IMAGES,
    ),
}


def _output_format(filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower()
    if ext == ".png":
        return "png"
    if ext in (".jpg", ".jpeg"):
        return "jpeg"
    raise ValueError(f"Unsupported image extension for {filename!r}")


def generate(client, filename, subject, style, dest_dir, *, size, quality, retries=3):
    prompt = f"{subject}, {style}"
    out_fmt = _output_format(filename)
    # Every demo product is a transparent cutout so the tile/card background shows through.
    if out_fmt != "png":
        raise ValueError(f"{filename}: a transparent cutout requires a .png filename")
    background = "transparent"
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            resp = client.images.generate(
                model="gpt-image-2.6-flare",
                prompt=prompt,
                size=size,
                quality=quality,
                output_format=out_fmt,
                background=background,
                n=1,
            )
            data = base64.b64decode(resp.data[0].b64_json)
            os.makedirs(dest_dir, exist_ok=True)
            path = os.path.join(dest_dir, filename)
            with open(path, "wb") as f:
                f.write(data)
            return len(data)
        except Exception as e:  # noqa: BLE001 - surface + retry on any API error
            last_err = e
            wait = 2 * attempt
            print(f"    ! attempt {attempt}/{retries} failed: {e} (retrying in {wait}s)")
            time.sleep(wait)
    raise RuntimeError(f"Giving up on {filename}: {last_err}")


def main():
    ap = argparse.ArgumentParser(description="Generate demo product images via gpt-image-2.6-flare")
    ap.add_argument("--force", action="store_true", help="Overwrite files that already exist")
    ap.add_argument("--only", default="", help="Comma-separated filenames to generate (subset)")
    ap.add_argument("--size", default="1024x1024", help="1024x1024 | 1024x1536 | 1536x1024 | auto")
    ap.add_argument("--quality", default="high", help="low | medium | high | auto")
    args = ap.parse_args()

    if not os.environ.get("OPENAI_API_KEY"):
        sys.exit("Set OPENAI_API_KEY first (export OPENAI_API_KEY=sk-...).")

    try:
        from openai import OpenAI
    except ImportError:
        sys.exit("Install the SDK first:  pip install 'openai>=1.0'")

    client = OpenAI()

    only = {name.strip() for name in args.only.split(",") if name.strip()}
    if only:
        unknown = only - set(MANIFEST)
        if unknown:
            sys.exit(f"Unknown filename(s): {', '.join(sorted(unknown))}")
        targets = {k: MANIFEST[k] for k in only}
    else:
        targets = MANIFEST

    total = len(targets)
    done = skipped = 0
    for i, (filename, entry) in enumerate(sorted(targets.items()), 1):
        subject, style = entry[0], entry[1]
        dest_dir = entry[2] if len(entry) > 2 else IMAGES_DIR
        path = os.path.join(dest_dir, filename)
        if os.path.exists(path) and not args.force:
            print(f"[{i}/{total}] skip (exists): {filename}   — use --force to overwrite")
            skipped += 1
            continue
        print(f"[{i}/{total}] generating: {filename} -> {os.path.relpath(dest_dir)}/ ...")
        nbytes = generate(client, filename, subject, style, dest_dir, size=args.size, quality=args.quality)
        print(f"           ✓ wrote {nbytes // 1024} KB")
        done += 1

    print(f"\nDone. generated={done}  skipped={skipped}")


if __name__ == "__main__":
    main()
