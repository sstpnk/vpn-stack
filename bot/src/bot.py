import asyncio
import html
import json
import logging
import os
import re
from datetime import datetime, timezone
from functools import wraps
from io import BytesIO

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import NetworkError, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from wgapi import WGEasyAPI
from xray_manager import XrayManager

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

wg = WGEasyAPI()
xray = XrayManager()

ALLOWED_USERNAMES = {
    u.strip().lstrip("@")
    for u in os.environ.get("ALLOWED_USERNAMES", "").split(",")
    if u.strip()
}

WAITING_FOR_NAME = 1
WAITING_FOR_SEARCH = 2
WAITING_FOR_RENAME = 3
WAITING_FOR_VLESS_NAME = 4

PAGE_SIZE = 8

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["📋 AWG Peers", "➕ Create Peer"],
        ["📥 Get Peer Config", "🗑 Delete Peer"],
        ["🔗 VLESS Links", "➕ Create VLESS"],
        ["🗑 Delete VLESS", "🔍 Search Assets"],
    ],
    resize_keyboard=True,
)

CANCEL_CONV_KB = InlineKeyboardMarkup([[
    InlineKeyboardButton("❌ Cancel", callback_data="cancel_conv"),
]])

PEER_SELECT_TITLE = {
    "cfg": "Select peer to download config:",
    "del": "Select peer to delete:",
}

INLINE_MENU = InlineKeyboardMarkup([
    [
        InlineKeyboardButton("📋 AWG Peers", callback_data="menu:list"),
        InlineKeyboardButton("➕ Create Peer", callback_data="menu:create"),
    ],
    [
        InlineKeyboardButton("📥 Get Peer Config", callback_data="menu:config"),
        InlineKeyboardButton("🗑 Delete Peer", callback_data="menu:delete"),
    ],
    [
        InlineKeyboardButton("🔗 VLESS Links", callback_data="menu:vless_list"),
        InlineKeyboardButton("➕ Create VLESS", callback_data="menu:vless_create"),
    ],
    [
        InlineKeyboardButton("🗑 Delete VLESS", callback_data="menu:vless_delete"),
        InlineKeyboardButton("🔍 Search Assets", callback_data="menu:search"),
    ],
])

AMNEZIA_LINKS = (
    "\n\n📱 <b>Install a client — two recommended options:</b>\n\n"
    "<b>NyameBox (NekoBox for PC)</b> — Windows, sing-box, VLESS + AmneziaWG\n"
    '  <a href="https://github.com/qr243vbi/nekobox/releases">GitHub Releases</a>\n\n'
    "<b>NekoBox</b> — Android, sing-box, VLESS + AmneziaWG\n"
    '  <a href="https://github.com/qr243vbi/NekoBox">GitHub</a> · '
    '<a href="https://play.google.com/store/apps/details?id=org.amnezia.awg">Google Play (AmneziaWG)</a>\n\n'
    "<b>AmneziaWG</b> — iOS, macOS, Windows (альтернатива)\n"
    '  <a href="https://apps.apple.com/us/app/amneziawg/id6478942365">iOS &amp; macOS</a> · '
    '<a href="https://github.com/amnezia-vpn/amneziawg-windows-client/releases">Windows</a>'
)


def _with_host_prefix(address: str) -> str:
    """Return a CIDR address; sing-box decodes endpoint addresses as netip.Prefix."""
    address = address.strip()
    if not address or "/" in address:
        return address
    return f"{address}/128" if ":" in address else f"{address}/32"


def generate_nekobox_json(conf_text: str) -> bytes:
    """Parse AmneziaWG .conf and generate NekoBox/sing-box endpoint JSON."""
    ep = {"type": "proxy", "useIntegratedTun": False}

    interface = re.search(r"\[Interface\](.*?)(?=\[Peer\]|$)", conf_text, re.DOTALL)
    peer_sec = re.search(r"\[Peer\](.*?)$", conf_text, re.DOTALL)

    if interface:
        for line in interface.group(1).split("\n"):
            line = line.strip()
            if "=" not in line:
                continue
            k, v = (x.strip() for x in line.split("=", 1))
            if k.startswith("#"):
                continue
            kl = k.lower()
            if k == "PrivateKey":
                ep["private_key"] = v
            elif k == "Address":
                ep["address"] = [
                    _with_host_prefix(item) for item in v.split(",") if item.strip()
                ]
            elif k == "DNS":
                ep["dns"] = v
            elif k == "MTU":
                ep["mtu"] = int(v)
            elif k in ("Jc", "Jmin", "Jmax", "S1", "S2", "S3", "S4"):
                ep[kl] = int(v)
            elif k in ("H1", "H2", "H3", "H4", "I1", "I2", "I3", "I4", "I5"):
                ep[kl] = v
            elif k in (
                "HeaderProtectionKey",
                "ContentPaddingAddition",
                "RekeyAfterTime",
                "RekeyTimeout",
                "RejectAfterTime",
                "KeepaliveTimeout",
                "MaxHandshakeAttempts",
                "RandomTrailers",
                "DisableCookies",
            ):
                ep[re.sub(r"(?<!^)(?=[A-Z])", "_", k).lower()] = v

    if peer_sec:
        peer = {}
        for line in peer_sec.group(1).split("\n"):
            line = line.strip()
            if "=" not in line:
                continue
            k, v = (x.strip() for x in line.split("=", 1))
            if k.startswith("#"):
                continue
            if k == "PublicKey":
                peer["public_key"] = v
            elif k == "PresharedKey":
                peer["pre_shared_key"] = v
            elif k == "AllowedIPs":
                peer["allowed_ips"] = v
            elif k == "Endpoint":
                peer["endpoint"] = v
            elif k == "PersistentKeepalive":
                peer["persistent_keepalive"] = v
        if peer:
            ep["peers"] = [peer]

    return json.dumps({"endpoints": [ep]}, indent=2, ensure_ascii=False).encode("utf-8")


# ── Helpers ───────────────────────────────────────────────────────────────────

def is_allowed(update: Update) -> bool:
    user = update.effective_user
    return user is not None and user.username in ALLOWED_USERNAMES


def require_access(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not is_allowed(update):
            await update.effective_message.reply_text("Access denied.")
            return ConversationHandler.END
        return await func(update, context)
    return wrapper


def filter_clients(clients: list, query: str) -> list:
    if not query:
        return clients
    q = query.lower()
    return [c for c in clients if q in c.get("name", "").lower()]


def peers_keyboard(clients: list, action: str, page: int = 0) -> InlineKeyboardMarkup:
    """Paginated inline keyboard for a peer list. action: 'cfg' or 'del'."""
    total = len(clients)
    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))

    rows = []
    for c in clients[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]:
        name = c.get("name", str(c["id"]))
        if action == "cfg":
            rows.append([InlineKeyboardButton(f"📄 {name}", callback_data=f"cfg:{c['id']}")])
        else:
            rows.append([InlineKeyboardButton(
                f"🗑 {name}",
                callback_data=f"del:{c['id']}:{name[:40]}",
            )])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀", callback_data=f"pg:{action}:{page - 1}"))
    if total_pages > 1:
        nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav.append(InlineKeyboardButton("▶", callback_data=f"pg:{action}:{page + 1}"))
    if nav:
        rows.append(nav)

    rows.append([InlineKeyboardButton("Cancel", callback_data="cancel")])
    return InlineKeyboardMarkup(rows)


def format_peers_text(clients: list) -> str:
    lines = []
    for c in clients:
        status = "🟢" if c.get("enabled") else "🔴"
        name = html.escape(c.get("name", "?"))
        addr = c.get("ipv4Address") or c.get("address") or "N/A"
        hs = c.get("latestHandshakeAt")
        if hs:
            hs_dt = datetime.fromisoformat(hs.replace("Z", "+00:00"))
            ago = int((datetime.now(timezone.utc) - hs_dt).total_seconds())
            handshake = f"{ago}s ago"
        else:
            handshake = "never"
        rx = c.get("transferRx") or 0
        tx = c.get("transferTx") or 0
        rx_str = f"{rx/1024/1024:.1f} MB" if rx > 1024*1024 else f"{rx/1024:.1f} KB"
        tx_str = f"{tx/1024/1024:.1f} MB" if tx > 1024*1024 else f"{tx/1024:.1f} KB"
        lines.append(
            f"{status} <b>{name}</b>  —  {addr}  <i>({handshake})</i>\n"
            f"⬇️ {rx_str}  ⬆️ {tx_str}"
        )
    return "\n\n".join(lines)


async def _show_peer_selection(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str):
    try:
        clients = wg.list_clients()
    except Exception as e:
        await update.message.reply_text(f"API error: {e}")
        return
    if not clients:
        await update.message.reply_text("No peers found.")
        return
    context.user_data[f"{action}_filter"] = ""
    await update.message.reply_text(
        PEER_SELECT_TITLE[action],
        reply_markup=peers_keyboard(clients, action),
    )


# ── Commands ──────────────────────────────────────────────────────────────────

@require_access
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("WireGuard Manager", reply_markup=MAIN_KEYBOARD)


@require_access
async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("WireGuard Manager", reply_markup=INLINE_MENU)


@require_access
async def list_peers(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        clients = wg.list_clients()
    except Exception as e:
        await update.message.reply_text(f"API error: {e}")
        return

    if not clients:
        await update.message.reply_text("No peers found.")
        return
    await update.message.reply_text(format_peers_text(clients), parse_mode="HTML")


@require_access
async def config_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _show_peer_selection(update, context, "cfg")


@require_access
async def delete_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _show_peer_selection(update, context, "del")


# ── VLESS management ──────────────────────────────────────────────────────────

def vless_delete_keyboard(clients: list[dict]) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            f"🗑 {client['name']}",
            callback_data=f"vldel:{client['id']}",
        )]
        for client in clients
    ]
    rows.append([InlineKeyboardButton("Cancel", callback_data="cancel")])
    return InlineKeyboardMarkup(rows)


async def send_vless_connection(
    message,
    connection: dict,
    created: bool = False,
    include_client_config: bool = False,
):
    title = (
        f"✅ VLESS <b>{html.escape(connection['name'])}</b> created"
        if created
        else f"🔗 <b>{html.escape(connection['name'])}</b>"
    )
    await message.reply_text(
        f"{title}\n\n<code>{html.escape(connection['link'])}</code>",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )

    if include_client_config:
        config_data = json.dumps(
            connection["client_config"],
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        await message.reply_document(
            document=BytesIO(config_data),
            filename=f"vless-{connection['id'][:8]}-xray.json",
            caption="Xray/NekoBox client JSON with recommended Mux settings.",
        )


@require_access
async def vless_create_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args:
        try:
            connection = xray.create_client(" ".join(context.args))
            await send_vless_connection(
                update.message,
                connection,
                created=True,
                include_client_config=True,
            )
        except Exception as e:
            logger.exception("Failed to create VLESS connection")
            await update.message.reply_text(f"Xray error: {e}")
        return ConversationHandler.END

    await update.message.reply_text("Enter VLESS connection name:", reply_markup=CANCEL_CONV_KB)
    return WAITING_FOR_VLESS_NAME


@require_access
async def vless_create_receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        connection = xray.create_client(update.message.text)
        await send_vless_connection(
            update.message,
            connection,
            created=True,
            include_client_config=True,
        )
    except Exception as e:
        logger.exception("Failed to create VLESS connection")
        await update.message.reply_text(f"Xray error: {e}")
    return ConversationHandler.END


@require_access
async def vless_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        clients = xray.list_clients()
        if not clients:
            await update.message.reply_text("No VLESS connections found.")
            return
        for client in clients:
            await send_vless_connection(update.message, client)
    except Exception as e:
        logger.exception("Failed to list VLESS connections")
        await update.message.reply_text(f"Xray error: {e}")


@require_access
async def vless_delete_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        clients = xray.list_clients()
        if not clients:
            await update.message.reply_text("No VLESS connections found.")
            return
        await update.message.reply_text(
            "Select VLESS connection to delete:",
            reply_markup=vless_delete_keyboard(clients),
        )
    except Exception as e:
        logger.exception("Failed to list VLESS connections for deletion")
        await update.message.reply_text(f"Xray error: {e}")


# ── Create peer conversation ──────────────────────────────────────────────────

@require_access
async def create_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Enter peer name:", reply_markup=CANCEL_CONV_KB)
    return WAITING_FOR_NAME


@require_access
async def create_receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()
    if not name:
        await update.message.reply_text("Name cannot be empty. Enter peer name:")
        return WAITING_FOR_NAME

    try:
        result = wg.create_client(name)
        client_id = result.get("id") or result.get("clientId")
        if not client_id:
            raise RuntimeError("Peer was created, but its ID was not returned")

        config_data, filename = wg.get_client_config(client_id)
        await update.message.reply_document(
            document=BytesIO(config_data),
            filename=filename,
            caption=f"✅ Peer <b>{html.escape(name)}</b> created!",
            parse_mode="HTML",
        )
        nekobox_json = generate_nekobox_json(config_data.decode("utf-8"))
        await update.message.reply_document(
            document=BytesIO(nekobox_json),
            filename=f"nekobox-{filename}",
            caption="NekoBox/NyameBox JSON config — импортируйте в приложение вместо .conf, "
                    "если .conf даёт неверную структуру.",
        )
    except Exception as e:
        await update.message.reply_text(f"API error: {e}")

    return ConversationHandler.END


# ── Search conversation ───────────────────────────────────────────────────────

@require_access
async def search_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args:
        await _do_search(update, " ".join(context.args))
        return ConversationHandler.END
    await update.message.reply_text("Enter peer or VLESS name:")
    return WAITING_FOR_SEARCH


@require_access
async def search_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _do_search(update, update.message.text.strip())
    return ConversationHandler.END


async def _do_search(update: Update, term: str):
    if not term:
        await update.message.reply_text("Search term cannot be empty.")
        return

    peer_error = None
    vless_error = None
    try:
        peers = filter_clients(wg.list_clients(), term)
    except Exception as e:
        logger.exception("Failed to search AWG peers")
        peers = []
        peer_error = str(e)

    try:
        vless_clients = filter_clients(xray.list_clients(), term)
    except Exception as e:
        logger.exception("Failed to search VLESS connections")
        vless_clients = []
        vless_error = str(e)

    if not peers and not vless_clients:
        errors = []
        if peer_error:
            errors.append(f"AWG API: {html.escape(peer_error)}")
        if vless_error:
            errors.append(f"Xray: {html.escape(vless_error)}")
        suffix = f"\n\n{' | '.join(errors)}" if errors else ""
        await update.message.reply_text(
            f"No assets matching <b>{html.escape(term)}</b>.{suffix}",
            parse_mode="HTML",
        )
        return

    keyboard = []
    for c in peers:
        name = c.get("name", str(c["id"]))
        keyboard.append([
            InlineKeyboardButton(f"📄 {name}", callback_data=f"cfg:{c['id']}"),
            InlineKeyboardButton("✏️", callback_data=f"ren:{c['id']}:{name[:40]}"),
            InlineKeyboardButton("🗑", callback_data=f"del:{c['id']}:{name[:40]}"),
        ])
    for client in vless_clients:
        name = client.get("name", client["id"])
        keyboard.append([
            InlineKeyboardButton(
                f"🔗 {name}",
                callback_data=f"vllink:{client['id']}",
            ),
            InlineKeyboardButton(
                "🗑",
                callback_data=f"vldel:{client['id']}",
            ),
        ])
    keyboard.append([InlineKeyboardButton("Close", callback_data="cancel")])

    summary = [
        f"Found assets matching <b>{html.escape(term)}</b>:",
        f"📋 AWG peers: <b>{len(peers)}</b>",
        f"🔗 VLESS links: <b>{len(vless_clients)}</b>",
    ]
    if peer_error:
        summary.append(f"⚠️ AWG API: {html.escape(peer_error)}")
    if vless_error:
        summary.append(f"⚠️ Xray: {html.escape(vless_error)}")

    await update.message.reply_text(
        "\n".join(summary),
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode="HTML",
    )


async def cancel_conv(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Cancelled.", reply_markup=MAIN_KEYBOARD)
    return ConversationHandler.END


async def cancel_from_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text("Cancelled.")
    return ConversationHandler.END


# ── Rename peer conversation ──────────────────────────────────────────────────

async def rename_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_allowed(update):
        await query.edit_message_text("Access denied.")
        return ConversationHandler.END

    parts = query.data.split(":", 2)
    context.user_data["rename_id"] = parts[1]
    context.user_data["rename_old"] = parts[2] if len(parts) > 2 else parts[1]

    await query.message.reply_text(
        f"Enter new name for <b>{html.escape(context.user_data['rename_old'])}</b>:",
        parse_mode="HTML",
        reply_markup=CANCEL_CONV_KB,
    )
    return WAITING_FOR_RENAME


@require_access
async def rename_receive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    new_name = update.message.text.strip()
    if not new_name:
        await update.message.reply_text("Name cannot be empty. Enter new name:")
        return WAITING_FOR_RENAME

    client_id = context.user_data.get("rename_id")
    old_name = context.user_data.get("rename_old", client_id)
    try:
        wg.rename_client(client_id, new_name)
        await update.message.reply_text(
            f"✅ <b>{html.escape(old_name)}</b> → <b>{html.escape(new_name)}</b>",
            parse_mode="HTML",
        )
    except Exception as e:
        await update.message.reply_text(f"API error: {e}")

    return ConversationHandler.END


# ── Callback handler ──────────────────────────────────────────────────────────

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_allowed(update):
        await query.edit_message_text("Access denied.")
        return

    data = query.data

    if data == "noop":
        return

    if data == "cancel":
        await query.edit_message_text("Cancelled.")
        return

    # ── Inline menu ──
    if data.startswith("menu:"):
        action = data[5:]

        if action == "list":
            try:
                clients = wg.list_clients()
            except Exception as e:
                await query.message.reply_text(f"API error: {e}")
                return
            text = format_peers_text(clients) if clients else "No peers found."
            await query.message.reply_text(text, parse_mode="HTML")

        elif action == "create":
            await query.message.reply_text("Use /create &lt;name&gt; to create a new peer.", parse_mode="HTML")

        elif action == "search":
            await query.message.reply_text(
                "Use /search &lt;name&gt; to find AWG peers and VLESS links.",
                parse_mode="HTML",
            )

        elif action == "vless_create":
            await query.message.reply_text(
                "Use /vless_create &lt;name&gt; or the ➕ Create VLESS keyboard button.",
                parse_mode="HTML",
            )

        elif action == "vless_list":
            try:
                clients = xray.list_clients()
                if not clients:
                    await query.message.reply_text("No VLESS connections found.")
                    return
                await query.edit_message_text(f"Found {len(clients)} VLESS connection(s).")
                for client in clients:
                    await send_vless_connection(query.message, client)
            except Exception as e:
                logger.exception("Failed to list VLESS connections")
                await query.edit_message_text(f"Xray error: {e}")

        elif action == "vless_delete":
            try:
                clients = xray.list_clients()
                if not clients:
                    await query.edit_message_text("No VLESS connections found.")
                    return
                await query.edit_message_text(
                    "Select VLESS connection to delete:",
                    reply_markup=vless_delete_keyboard(clients),
                )
            except Exception as e:
                logger.exception("Failed to list VLESS connections for deletion")
                await query.edit_message_text(f"Xray error: {e}")

        elif action in ("config", "delete"):
            try:
                clients = wg.list_clients()
            except Exception as e:
                await query.message.reply_text(f"API error: {e}")
                return
            if not clients:
                await query.message.reply_text("No peers found.")
                return
            act = "cfg" if action == "config" else "del"
            context.user_data[f"{act}_filter"] = ""
            await query.edit_message_text(PEER_SELECT_TITLE[act], reply_markup=peers_keyboard(clients, act))
        return

    # ── Pagination ──
    if data.startswith("pg:"):
        _, act, page_str = data.split(":")
        page = int(page_str)
        try:
            clients = wg.list_clients()
        except Exception as e:
            await query.edit_message_text(f"API error: {e}")
            return
        q = context.user_data.get(f"{act}_filter", "")
        filtered = filter_clients(clients, q)
        if not filtered:
            await query.edit_message_text("No peers found.")
            return
        title = PEER_SELECT_TITLE[act]
        if q:
            title += f"\n🔍 <i>{html.escape(q)}</i>"
        await query.edit_message_text(
            title,
            reply_markup=peers_keyboard(filtered, act, page),
            parse_mode="HTML",
        )
        return

    # ── Config download ──
    if data.startswith("cfg:"):
        client_id = data[4:]
        try:
            config_data, filename = wg.get_client_config(client_id)
            await query.edit_message_text("Here is your config:")
            await query.message.reply_document(
                document=BytesIO(config_data),
                filename=filename,
                caption=AMNEZIA_LINKS,
                parse_mode="HTML",
            )
            nekobox_json = generate_nekobox_json(config_data.decode("utf-8"))
            await query.message.reply_document(
                document=BytesIO(nekobox_json),
                filename=f"nekobox-{filename}",
                caption="NekoBox/NyameBox JSON config — импортируйте как JSON.",
            )
        except Exception as e:
            await query.edit_message_text(f"API error: {e}")
        return

    # ── Delete ──
    if data.startswith("del:"):
        parts = data.split(":", 2)
        client_id = parts[1]
        name = parts[2] if len(parts) > 2 else client_id
        await query.edit_message_text(
            f"Delete peer <b>{html.escape(name)}</b>?",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Yes, delete", callback_data=f"delconfirm:{client_id}"),
                InlineKeyboardButton("❌ Cancel", callback_data="cancel"),
            ]]),
            parse_mode="HTML",
        )
        return

    if data.startswith("delconfirm:"):
        client_id = data[11:]
        try:
            wg.delete_client(client_id)
            await query.edit_message_text("✅ Peer deleted.")
        except Exception as e:
            await query.edit_message_text(f"API error: {e}")
        return

    # ── VLESS link/delete ──
    if data.startswith("vllink:"):
        client_id = data[7:]
        try:
            client = next(
                item for item in xray.list_clients()
                if item["id"] == client_id
            )
            await send_vless_connection(query.message, client)
        except StopIteration:
            await query.edit_message_text("VLESS connection not found.")
        except Exception as e:
            logger.exception("Failed to load VLESS connection")
            await query.edit_message_text(f"Xray error: {e}")
        return

    if data.startswith("vldel:"):
        client_id = data[6:]
        try:
            client = next(
                item for item in xray.list_clients()
                if item["id"] == client_id
            )
        except StopIteration:
            await query.edit_message_text("VLESS connection not found.")
            return
        except Exception as e:
            logger.exception("Failed to load VLESS connection")
            await query.edit_message_text(f"Xray error: {e}")
            return

        await query.edit_message_text(
            f"Delete VLESS connection <b>{html.escape(client['name'])}</b>?",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    "✅ Yes, delete",
                    callback_data=f"vldelconfirm:{client_id}",
                ),
                InlineKeyboardButton("❌ Cancel", callback_data="cancel"),
            ]]),
            parse_mode="HTML",
        )
        return

    if data.startswith("vldelconfirm:"):
        client_id = data[13:]
        try:
            deleted = xray.delete_client(client_id)
            await query.edit_message_text(
                f"✅ VLESS connection <b>{html.escape(deleted['name'])}</b> deleted.",
                parse_mode="HTML",
            )
        except Exception as e:
            logger.exception("Failed to delete VLESS connection")
            await query.edit_message_text(f"Xray error: {e}")
        return


# ── Polling guard ─────────────────────────────────────────────────────────────

# Telegram rejects getUpdates (Conflict) while a webhook is registered for the bot,
# and PTB removes the webhook only during its startup bootstrap. If anything sets it
# again later, the bot silently stops receiving updates, so keep checking.
WEBHOOK_CHECK_INTERVAL = max(60, int(os.environ.get("WEBHOOK_CHECK_INTERVAL", "300")))


async def delete_webhook_if_set(app: Application, *, drop_pending: bool) -> None:
    try:
        info = await app.bot.get_webhook_info()
    except TelegramError as exc:
        logger.warning("Could not read webhook info: %s", exc)
        return

    if not info.url:
        return

    logger.warning("Webhook %s is set; removing it so long polling can receive updates", info.url)
    try:
        await app.bot.delete_webhook(drop_pending_updates=drop_pending)
    except TelegramError as exc:
        logger.error("Failed to delete webhook %s: %s", info.url, exc)


async def watch_for_webhook(app: Application) -> None:
    while True:
        await asyncio.sleep(WEBHOOK_CHECK_INTERVAL)
        await delete_webhook_if_set(app, drop_pending=True)


async def on_startup(app: Application) -> None:
    await delete_webhook_if_set(app, drop_pending=True)
    app.bot_data["webhook_watchdog"] = asyncio.create_task(watch_for_webhook(app))


async def on_shutdown(app: Application) -> None:
    watchdog = app.bot_data.pop("webhook_watchdog", None)
    if watchdog is None:
        return
    watchdog.cancel()
    try:
        await watchdog
    except asyncio.CancelledError:
        pass


# ── Main ──────────────────────────────────────────────────────────────────────

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    error = context.error
    if isinstance(error, NetworkError):
        logger.warning("Telegram network error while processing update=%r: %s", update, error)
        return
    logger.exception("Unhandled bot error while processing update=%r", update, exc_info=error)


def main():
    token = os.environ["BOT_TOKEN"]
    app = (
        Application.builder()
        .token(token)
        .post_init(on_startup)
        .post_shutdown(on_shutdown)
        .build()
    )

    kb_buttons = [
        "📋 AWG Peers",
        "➕ Create Peer",
        "📥 Get Peer Config",
        "🗑 Delete Peer",
        "🔗 VLESS Links",
        "➕ Create VLESS",
        "🗑 Delete VLESS",
        "🔍 Search Assets",
    ]
    kb_filter = filters.Text(kb_buttons)
    cancel_cb = CallbackQueryHandler(cancel_from_button, pattern="^cancel_conv$")

    conv_handler = ConversationHandler(
        entry_points=[
            MessageHandler(filters.Text(["➕ Create Peer"]), create_start),
            CommandHandler("create", create_start),
            MessageHandler(filters.Text(["🔍 Search Assets"]), search_start),
            CommandHandler("search", search_start),
            MessageHandler(filters.Text(["➕ Create VLESS"]), vless_create_start),
            CommandHandler("vless_create", vless_create_start),
            CallbackQueryHandler(rename_start, pattern="^ren:"),
        ],
        states={
            WAITING_FOR_NAME: [
                MessageHandler(kb_filter, cancel_conv),
                cancel_cb,
                MessageHandler(filters.TEXT & ~filters.COMMAND, create_receive_name),
            ],
            WAITING_FOR_SEARCH: [
                MessageHandler(kb_filter, cancel_conv),
                cancel_cb,
                MessageHandler(filters.TEXT & ~filters.COMMAND, search_receive),
            ],
            WAITING_FOR_RENAME: [
                MessageHandler(kb_filter, cancel_conv),
                cancel_cb,
                MessageHandler(filters.TEXT & ~filters.COMMAND, rename_receive),
            ],
            WAITING_FOR_VLESS_NAME: [
                MessageHandler(kb_filter, cancel_conv),
                cancel_cb,
                MessageHandler(filters.TEXT & ~filters.COMMAND, vless_create_receive_name),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel_conv),
            MessageHandler(kb_filter, cancel_conv),
        ],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(conv_handler)
    app.add_handler(MessageHandler(filters.Text(["📋 AWG Peers"]), list_peers))
    app.add_handler(MessageHandler(filters.Text(["📥 Get Peer Config"]), config_menu))
    app.add_handler(MessageHandler(filters.Text(["🗑 Delete Peer"]), delete_menu))
    app.add_handler(MessageHandler(filters.Text(["🔗 VLESS Links"]), vless_list))
    app.add_handler(CommandHandler("vless_list", vless_list))
    app.add_handler(MessageHandler(filters.Text(["🗑 Delete VLESS"]), vless_delete_menu))
    app.add_handler(CommandHandler("vless_delete", vless_delete_menu))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_error_handler(error_handler)

    logger.info("Bot started, allowed users: %s", ALLOWED_USERNAMES)
    app.run_polling()


if __name__ == "__main__":
    main()
