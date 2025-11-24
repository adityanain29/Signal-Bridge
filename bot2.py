import os
import logging
import re
import asyncio
import random
from typing import Any, Callable, Optional
from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatMemberStatus
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    ConversationHandler,
    CallbackQueryHandler,
    filters,
)
from supabase import create_client, Client
from postgrest.exceptions import APIError

# --- Basic Setup ---
logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)
load_dotenv()

# --- Runtime tuning ---
MAX_RETRIES = 3
BACKOFF_BASE = 0.5
BACKOFF_MAX = 4.0

# --- Environment Variable Loading & Supabase Connection ---
TELEGRAM_TOKEN = os.getenv("TELEGRAM_DELIVERY_BOT_TOKEN")
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")
if not all([TELEGRAM_TOKEN, SUPABASE_URL, SUPABASE_KEY]):
    raise ValueError("One or more essential environment variables are missing.")
try:
    supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
    logger.info("Successfully connected to Supabase.")
except Exception as e:
    logger.error(f"Failed to connect to Supabase: {e}")
    exit()

# --- Conversation States ---
GETTING_NUMBER, CONFIRMING_NUMBER = range(2)
CONFIRMING_DELETE = 1
SETTINGS_MENU, MANAGE_CHANNELS_MENU = range(2, 4)
GETTING_CHANNEL_INFO = 1 # Renamed for clarity

# --- Helper Functions ---
async def _run_blocking(fn: Callable[[], Any]) -> Any:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, fn)

async def supabase_call(fn: Callable[[], Any], op_name: str, retries: int = MAX_RETRIES) -> Any:
    delay = BACKOFF_BASE
    for attempt in range(1, retries + 1):
        try:
            return await _run_blocking(fn)
        except APIError as e:
            code = getattr(e, "code", None)
            # Do not retry unique violation or invalid input
            if str(code) in ("23505", "22P02"):
                raise
            if attempt == retries:
                logger.error(f"{op_name} failed after {attempt} attempts: {e}")
                raise
            jitter = random.uniform(0, 0.25)
            await asyncio.sleep(min(delay, BACKOFF_MAX) + jitter)
            delay *= 2
        except Exception as e:
            if attempt == retries:
                logger.error(f"{op_name} failed after {attempt} attempts: {e}")
                raise
            jitter = random.uniform(0, 0.25)
            await asyncio.sleep(min(delay, BACKOFF_MAX) + jitter)
            delay *= 2

async def get_user_record(user_id: int):
    """Fetches a user record from the database."""
    try:
        response = await supabase_call(lambda: supabase.table("users").select("id, whatsapp_number").eq("telegram_id", user_id).single().execute(), "get_user_record")
        return response.data
    except APIError:
        return None
    except Exception as e:
        logger.error(f"Database error while fetching user {user_id}: {e}")
        return None

# --- Main Command Handlers ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Sends a welcome message and instructions."""
    user = update.effective_user
    welcome_message = (
        f"Hello {user.first_name}! 👋\n\n"
        "Welcome to the ACME Signal Delivery Service.\n\n"
        "<b>Process:</b>\n"
        "1. Use /subscribe to link your WhatsApp number.\n"
        "2. Create a private Telegram Channel.\n"
        "3. Add this bot as an Administrator to your channel.\n"
        "4. Add the Generator Bot as an Admin with 'Post Messages' rights.\n"
        "5. Use /register_channel here in our private chat to link your channel.\n\n"
        "<b>Available Commands:</b>\n"
        "• /settings - Update number or manage channels.\n"
        "• /unsubscribe - Delete your data.\n"
        "• /help - Show this message again."
    )
    await update.message.reply_html(welcome_message)

async def ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("pong")

# --- Subscription Conversation ---
async def subscribe_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Starts the subscription conversation."""
    user = update.effective_user
    if update.effective_chat and update.effective_chat.type != 'private':
        await update.message.reply_text("Please start a private chat with me to use this command.")
        return ConversationHandler.END
    logger.info(f"User {user.id} started subscription process.")
    existing_user = await get_user_record(user.id)
    if existing_user:
        await update.message.reply_text(f"You are already subscribed. Use /settings to manage your account.")
        return ConversationHandler.END
    await update.message.reply_text("Please send your WhatsApp number (e.g., +919876543210).\nSend /cancel to stop.")
    return GETTING_NUMBER

async def get_number(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    phone_number = update.message.text
    if not re.match(r"^\+\d{10,15}$", phone_number):
        await update.message.reply_text("That format seems incorrect. Please try again, starting with '+' (e.g., +919876543210).")
        return GETTING_NUMBER
    context.user_data['phone_number'] = phone_number
    keyboard = [[InlineKeyboardButton("✅ Yes, Save", callback_data="save_number"), InlineKeyboardButton("✏️ Edit", callback_data="edit_number")], [InlineKeyboardButton("❌ Cancel", callback_data="cancel_sub")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text(f"You entered: <b>{phone_number}</b>\nIs this correct?", reply_markup=reply_markup, parse_mode='HTML')
    return CONFIRMING_NUMBER

async def handle_number_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    choice = query.data
    user = query.from_user
    if choice == "edit_number":
        await query.edit_message_text("Okay, please send the correct number.")
        return GETTING_NUMBER
    if choice == "cancel_sub":
        await query.edit_message_text("Process canceled.")
        context.user_data.clear()
        return ConversationHandler.END
    if choice == "save_number":
        phone_number = context.user_data.get('phone_number')
        if not phone_number:
            await query.edit_message_text("Something went wrong. Please start over.")
            return ConversationHandler.END
        try:
            await supabase_call(lambda: supabase.table("users").upsert({"telegram_id": user.id, "whatsapp_number": phone_number}, on_conflict="telegram_id").execute(), "upsert_user")
            logger.info(f"Successfully saved/updated number for user {user.id}.")
            await query.edit_message_text("✅ Your phone number has been saved successfully!")
            context.user_data.clear()
            return ConversationHandler.END
        except APIError as e:
            logger.error(f"Failed to save number for user {user.id}. Error: {getattr(e, 'message', e)}")
            await query.edit_message_text("❌ A database error occurred. Please try again.")
            return ConversationHandler.END

# --- Channel Registration Conversation (IMPROVED) ---
async def register_channel_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    logger.info(f"User {user.id} starting channel registration.")
    if update.effective_chat and update.effective_chat.type != 'private':
        await update.message.reply_text("Please start a private chat with me to register a channel.")
        return ConversationHandler.END
    user_record = await get_user_record(user.id)
    if not user_record:
        await update.message.reply_text("You must /subscribe first before registering a channel.")
        return ConversationHandler.END
    
    instructions = (
        "To register your channel, please do the following:\n\n"
        "1. Add this bot as an Administrator to your channel.\n"
        "2. **Forward any message from that channel to me here.**\n\n"
        "For a public channel, you can also just send its username (e.g., @my_channel).\n\n"
        "You can send /cancel at any time to exit this process."
    )
    await update.message.reply_text(instructions)
    return GETTING_CHANNEL_INFO

async def handle_channel_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Handles both forwarded messages for private channels and usernames for public channels."""
    user = update.effective_user
    chat_info = None
    
    # Check if the message is forwarded from a channel
    if update.message.forward_from_chat and update.message.forward_from_chat.type == 'channel':
        chat_info = update.message.forward_from_chat
        logger.info(f"User {user.id} provided channel via forward: {chat_info.title} ({chat_info.id})")
    # Check if the message is a potential public channel username
    elif update.message.text:
        channel_name = update.message.text
        logger.info(f"User {user.id} provided channel identifier: {channel_name}")
        try:
            chat_info = await context.bot.get_chat(chat_id=channel_name)
        except Exception as e:
            logger.error(f"Could not get chat for identifier {channel_name}: {e}")
            await update.message.reply_text("I could not find that channel. Please ensure the username is correct or forward a message from the channel.")
            return GETTING_CHANNEL_INFO # Allow user to try again
    
    if not chat_info:
        await update.message.reply_text("I could not identify a channel from your message. Please forward a message from the channel or send its username.")
        return GETTING_CHANNEL_INFO

    # Now that we have chat_info, we can proceed with validation
    try:
        bot_member = await context.bot.get_chat_member(chat_id=chat_info.id, user_id=context.bot.id)
        if bot_member.status != ChatMemberStatus.ADMINISTRATOR:
            await update.message.reply_text("I am not an administrator in that channel. Please add me as an admin and try again by forwarding a new message.")
            return ConversationHandler.END

        user_record = await get_user_record(user.id)
        if not user_record:
            await update.message.reply_text("You must /subscribe first before registering a channel.")
            return ConversationHandler.END

        # Check if this channel is already registered
        existing = None
        try:
            resp = await supabase_call(lambda: supabase.table("client_channels").select("id,user_id").eq("telegram_channel_id", chat_info.id).single().execute(), "get_channel_mapping")
            existing = resp.data
        except APIError:
            existing = None

        if existing:
            if existing.get("user_id") != user_record["id"]:
                await update.message.reply_text("This channel is already registered to another account.")
                return ConversationHandler.END
            else:
                await update.message.reply_text("This channel is already linked to your account.")
                return ConversationHandler.END

        # Insert mapping (idempotent via on_conflict)
        await supabase_call(lambda: supabase.table("client_channels").upsert({"telegram_channel_id": chat_info.id, "user_id": user_record['id']}, on_conflict="telegram_channel_id").execute(), "link_channel")

        logger.info(f"Successfully registered channel {chat_info.id} for user {user.id}.")
        await update.message.reply_text(f"✅ Success! The channel '{chat_info.title}' is now linked to your account.")
        return ConversationHandler.END

    except APIError as e:
        code = getattr(e, "code", None)
        if str(code) == "23505":
            await update.message.reply_text("This channel is already registered to an account.")
        else:
            logger.error(f"Database error during channel registration: {e}")
            await update.message.reply_text("An unexpected database error occurred.")
        return ConversationHandler.END
    except Exception as e:
        logger.error(f"Error during channel registration for user {user.id}: {e}")
        await update.message.reply_text("An unexpected error occurred. Please ensure I have the correct permissions in the channel and try again.")
        return ConversationHandler.END

# --- Settings Conversation ---
async def settings_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    logger.info(f"User {user.id} accessed settings.")
    if not await get_user_record(user.id):
        await update.message.reply_text("You are not subscribed yet. Please use /subscribe first.")
        return ConversationHandler.END
    keyboard = [[InlineKeyboardButton("✏️ Update Phone Number", callback_data="update_number")], [InlineKeyboardButton("🔔 Manage Channels", callback_data="manage_channels")], [InlineKeyboardButton("Done", callback_data="close_settings")]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    await update.message.reply_text("<b>Settings Menu</b>", reply_markup=reply_markup, parse_mode='HTML')
    return SETTINGS_MENU

async def settings_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    choice = query.data
    if choice == "update_number":
        await query.edit_message_text("Please send your new WhatsApp number (e.g., +919876543210).")
        return GETTING_NUMBER
    elif choice == "manage_channels":
        return await manage_channels_menu(update, context)
    elif choice == "close_settings":
        await query.edit_message_text("Settings closed.")
        return ConversationHandler.END

async def manage_channels_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user = query.from_user
    try:
        user_record = await get_user_record(user.id)
        response = await supabase_call(lambda: supabase.table("client_channels").select("id, telegram_channel_id, is_active").eq("user_id", user_record['id']).execute(), "list_channels")
        channels = response.data
    except (APIError, TypeError, AttributeError) as e:
        logger.error(f"Failed to fetch channels for user {user.id}: {e}")
        await query.edit_message_text("Could not fetch your channel information.")
        return SETTINGS_MENU
    if not channels:
        keyboard = [[InlineKeyboardButton("⬅️ Back to Settings", callback_data="back_to_settings")]]
        await query.edit_message_text("You haven't registered any channels yet.", reply_markup=InlineKeyboardMarkup(keyboard))
        return MANAGE_CHANNELS_MENU
    keyboard = []
    for channel in channels:
        try:
            chat = await context.bot.get_chat(channel['telegram_channel_id'])
            channel_name = chat.title
        except Exception:
            channel_name = f"ID: {channel['telegram_channel_id']}"
        status_emoji = "✅ Active" if channel['is_active'] else "⏸️ Paused"
        callback = f"toggle_channel_{channel['id']}_{'pause' if channel['is_active'] else 'resume'}"
        keyboard.append([InlineKeyboardButton(f"{channel_name} ({status_emoji})", callback_data=callback)])
    keyboard.append([InlineKeyboardButton("⬅️ Back to Settings", callback_data="back_to_settings")])
    await query.edit_message_text("Select a channel to pause or resume WhatsApp notifications:", reply_markup=InlineKeyboardMarkup(keyboard))
    return MANAGE_CHANNELS_MENU

async def toggle_channel_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    _, channel_id, action = query.data.split("_")
    new_status = True if action == "resume" else False
    try:
        await supabase_call(lambda: supabase.table("client_channels").update({"is_active": new_status}).eq("id", channel_id).execute(), "update_channel_status")
        logger.info(f"User {query.from_user.id} set channel {channel_id} to {'active' if new_status else 'paused'}.")
    except APIError as e:
        logger.error(f"Failed to update channel {channel_id} status: {e.message}")
    return await manage_channels_menu(update, context)

async def back_to_settings(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.callback_query.answer()
    keyboard = [[InlineKeyboardButton("✏️ Update Phone Number", callback_data="update_number")], [InlineKeyboardButton("🔔 Manage Channels", callback_data="manage_channels")], [InlineKeyboardButton("Done", callback_data="close_settings")]]
    await update.callback_query.edit_message_text("<b>Settings Menu</b>", reply_markup=InlineKeyboardMarkup(keyboard), parse_mode='HTML')
    return SETTINGS_MENU

# --- Unsubscribe and Cancel ---
async def unsubscribe_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not await get_user_record(update.effective_user.id):
        await update.message.reply_text("You are not currently subscribed.")
        return ConversationHandler.END
    keyboard = [[InlineKeyboardButton("‼️ Yes, Delete My Data", callback_data="confirm_delete"), InlineKeyboardButton("No, Keep My Account", callback_data="cancel_delete")]]
    await update.message.reply_text("Are you sure? This will permanently delete your data.", reply_markup=InlineKeyboardMarkup(keyboard))
    return CONFIRMING_DELETE

async def handle_delete_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    if query.data == "cancel_delete":
        await query.edit_message_text("Unsubscribe canceled.")
        return ConversationHandler.END
    try:
        await supabase_call(lambda: supabase.table("users").delete().eq("telegram_id", query.from_user.id).execute(), "delete_user")
        logger.info(f"Successfully deleted data for user {query.from_user.id}.")
        await query.edit_message_text("You have been successfully unsubscribed.")
    except APIError as e:
        logger.error(f"Failed to delete user {query.from_user.id}: {getattr(e, 'message', e)}")
        await query.edit_message_text("❌ A database error occurred.")
    return ConversationHandler.END

async def cancel_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("Process canceled.")
    context.user_data.clear()
    return ConversationHandler.END

async def block_command_in_conv(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Informs the user they are in a process and must cancel first."""
    await update.message.reply_text("You are currently in a process. Please finish it or use /cancel to exit before starting a new command.")

async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.exception("Unhandled exception while handling update: %s", context.error)

def main() -> None:
    """Start the bot."""
    application = Application.builder().token(TELEGRAM_TOKEN).build()

    # A fallback handler to prevent users from getting stuck by using a new command mid-conversation
    command_blocker = MessageHandler(filters.COMMAND, block_command_in_conv)

    # --- Conversation Handlers ---
    subscribe_conv = ConversationHandler(
        entry_points=[CommandHandler("subscribe", subscribe_start)],
        states={
            GETTING_NUMBER: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_number)],
            CONFIRMING_NUMBER: [CallbackQueryHandler(handle_number_confirmation)],
        }, fallbacks=[CommandHandler("cancel", cancel_flow), command_blocker])

    unsubscribe_conv = ConversationHandler(
        entry_points=[CommandHandler("unsubscribe", unsubscribe_start)],
        states={CONFIRMING_DELETE: [CallbackQueryHandler(handle_delete_confirmation)]}, fallbacks=[command_blocker])
    
    register_channel_conv = ConversationHandler(
        entry_points=[CommandHandler("register_channel", register_channel_start)],
        states={
            GETTING_CHANNEL_INFO: [
                MessageHandler((filters.FORWARDED) | (filters.TEXT & ~filters.COMMAND), handle_channel_input)
            ]
        },
        fallbacks=[CommandHandler("cancel", cancel_flow), command_blocker],
        conversation_timeout=300,
    )

    settings_conv = ConversationHandler(
        entry_points=[CommandHandler("settings", settings_start)],
        states={
            SETTINGS_MENU: [CallbackQueryHandler(settings_choice)],
            GETTING_NUMBER: [MessageHandler(filters.TEXT & ~filters.COMMAND, get_number)],
            CONFIRMING_NUMBER: [CallbackQueryHandler(handle_number_confirmation)],
            MANAGE_CHANNELS_MENU: [
                CallbackQueryHandler(back_to_settings, pattern="^back_to_settings$"),
                CallbackQueryHandler(toggle_channel_status, pattern="^toggle_channel_")
            ]
        }, fallbacks=[CommandHandler("cancel", cancel_flow), command_blocker])

    # Add handlers to the application
    application.add_handler(subscribe_conv)
    application.add_handler(unsubscribe_conv)
    application.add_handler(register_channel_conv)
    application.add_handler(settings_conv)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", start))
    application.add_handler(CommandHandler("ping", ping))

    logger.info("Starting bot...")
    application.add_error_handler(error_handler)
    application.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()

