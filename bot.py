            audit("subscription_expired", 0, {"user_id": user_id, "channel_id": channel_id})
            log.info("Expired subscription removed: user=%s channel=%s", user_id, channel_id)
        except ApiTelegramException as exc:
            log.warning("Could not remove expired user=%s channel=%s: %s", user_id, channel_id, exc)
        except Exception:
            log.exception("Unexpected expiry error for user=%s", user_id)


# ---------------------------------------------------------------------------
# STARTUP
# ---------------------------------------------------------------------------

def main():
    connect_database()
    setup_indexes()

    web_thread = Thread(target=run_web, daemon=True)
    web_thread.start()

    scheduler = BackgroundScheduler(timezone=TIMEZONE_NAME)
    scheduler.add_job(
        kick_expired_users, "interval", minutes=EXPIRY_CHECK_MINUTES,
        id="expiry_worker", replace_existing=True, max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        send_expiry_reminders, "interval", minutes=5,
        id="expiry_reminders", replace_existing=True, max_instances=1, coalesce=True,
    )
    scheduler.add_job(
        qr_countdown_worker, "interval", seconds=QR_REFRESH_SECONDS,
        id="qr_countdown_worker", replace_existing=True, max_instances=1, coalesce=True,
    )
    scheduler.start()

    try:
        bot.remove_webhook()
        log.info("Bot started successfully")
        bot.infinity_polling(
            timeout=30,
            long_polling_timeout=25,
            skip_pending=True,
            allowed_updates=["message", "callback_query", "chat_join_request", "chat_member"],
        )
    except KeyboardInterrupt:
        log.info("Shutdown requested")
    finally:
        scheduler.shutdown(wait=False)
        mongo.close()


if __name__ == "__main__":
    main()
