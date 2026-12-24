#ifndef SYNC_SNAPSHOT_H
#define SYNC_SNAPSHOT_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define SYNC_MAX_CHECKINS 8
#define SYNC_MAX_REMINDERS 8
#define SYNC_MAX_CALENDAR_EVENTS 8
#define SYNC_MAX_ALERT_SOUNDS 128
#define SYNC_MAX_ALARMS 8
/* How late an alarm may still ring. The backend uses the same number
 * (RING_WINDOW_SECONDS in backend/jobs/device_sync.py). */
#define SYNC_ALARM_RING_WINDOW_SECONDS 600
#define SYNC_STR_ID_LEN 40
#define SYNC_STR_SHORT_LEN 32
#define SYNC_STR_TEXT_LEN 256
#define SYNC_STR_SHA256_LEN 65 // 64 hex chars + NUL
#define SYNC_STR_URL_LEN 80
#define SYNC_STR_ALARM_TITLE_LEN 128
#define SYNC_STR_ALARM_LOCATION_LEN 64

typedef struct {
    char id[SYNC_STR_ID_LEN];
    char category[SYNC_STR_SHORT_LEN];
    char prompt_text[SYNC_STR_TEXT_LEN];
    int64_t scheduled_at;
    bool has_fired_at;
    int64_t fired_at;
} sync_checkin_t;

typedef struct {
    char id[SYNC_STR_ID_LEN];
    char message[SYNC_STR_TEXT_LEN];
    int64_t due_at;
    bool has_event_uid;
    char event_uid[SYNC_STR_ID_LEN];
    bool has_alert_sound_id;
    char alert_sound_id[SYNC_STR_ID_LEN];
} sync_reminder_t;

typedef struct {
    char id[SYNC_STR_ID_LEN];
    char sha256[SYNC_STR_SHA256_LEN];
    int size_bytes;
    int volume; // 0-100, always populated (clamped; defaults to 100 if missing/malformed)
    char url[SYNC_STR_URL_LEN];
} sync_alert_sound_t;

/* One thing the device rings for by itself. The firmware also keeps these in
 * RTC memory across deep sleep, hence the shorter text than elsewhere. */
typedef struct {
    char id[SYNC_STR_ID_LEN];
    bool is_event; // rings until BOOT is pressed; anything else chimes once
    int64_t due_at;
    char title[SYNC_STR_ALARM_TITLE_LEN];
    char location[SYNC_STR_ALARM_LOCATION_LEN]; // empty = none
    bool has_event_start;
    int64_t event_start;
    char alert_sound_id[SYNC_STR_ID_LEN]; // empty = no particular sound, or one alert_sounds[] doesn't have
    int alert_sound_volume;               // meaningful only when alert_sound_id[0] != '\0'
} sync_alarm_t;

typedef struct {
    char uid[SYNC_STR_ID_LEN];
    char summary[SYNC_STR_TEXT_LEN];
    int64_t start;
    bool has_end;
    int64_t end;
} sync_calendar_event_t;

typedef struct {
    double temperature_c;
    int cloud_cover_pct;
    double precipitation_mm;
    double temperature_min_c;
    double temperature_max_c;
    int64_t sunrise;
    int64_t sunset;
} sync_weather_t;

typedef struct {
    bool has_now;
    int64_t now;

    bool has_timezone_posix;
    char timezone_posix[64];

    bool has_poll_interval_seconds;
    int poll_interval_seconds;

    bool has_bedtime;
    char bedtime[8];

    bool has_next_wake_at;
    int64_t next_wake_at;

    /* Each section below degrades independently: a malformed or missing
       section clears its *_valid/has_* flag but does not fail the parse
       of the rest of the document (spec's "degrade gracefully" rule). */
    bool checkins_valid;
    int checkins_count;
    sync_checkin_t checkins[SYNC_MAX_CHECKINS];

    bool reminders_valid;
    int reminders_count;
    sync_reminder_t reminders[SYNC_MAX_REMINDERS];

    bool calendar_events_valid;
    int calendar_events_count;
    sync_calendar_event_t calendar_events[SYNC_MAX_CALENDAR_EVENTS];

    bool alert_sounds_valid;
    int alert_sounds_count;
    sync_alert_sound_t alert_sounds[SYNC_MAX_ALERT_SOUNDS];

    bool alarms_valid;
    int alarms_count;
    sync_alarm_t alarms[SYNC_MAX_ALARMS];

    bool has_weather;
    sync_weather_t weather;
} sync_snapshot_t;

/* Parses `json_text` into `out` (zero-initialized internally first).
 * Returns false only if the root document itself isn't a parseable JSON
 * object; any other missing/malformed field just clears that field's own
 * validity flag instead of failing the whole parse. */
bool sync_snapshot_parse(const char *json_text, sync_snapshot_t *out);

/* Index of the soonest alarm that still has to ring, or -1. Skips alarms whose
 * id is in handled_ids and alarms that are more than
 * SYNC_ALARM_RING_WINDOW_SECONDS late. The result may be in the future or
 * already due -- the caller compares due_at against its own clock. */
int sync_next_alarm(const sync_alarm_t *alarms, int count,
                    const char handled_ids[][SYNC_STR_ID_LEN], int handled_count, int64_t now);

#ifdef __cplusplus
}
#endif

#endif // SYNC_SNAPSHOT_H
