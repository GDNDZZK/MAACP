/* SPDX-License-Identifier: AGPL-3.0-only
 *
 * Fake native MaaCore shared library for ABI, cross-thread callback,
 * `ctypes.string_at` buffer-lifetime, GC safety, and 16 MiB image buffer tests.
 *
 * Exports all non-Win32 symbols from MaaCore `AsstCaller.h` (v6.23.5).
 * Explicitly omits Win32 window-binding symbols (`AsstAttachWindow`,
 * `AsstAsyncAttachWindow`).
 */

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_WIN32)
#  define WIN32_LEAN_AND_MEAN
#  include <windows.h>
#  define ASST_API __declspec(dllexport)
#  define ASST_CALL __stdcall
typedef HANDLE native_thread_t;
#else
#  include <pthread.h>
#  include <unistd.h>
#  define ASST_API __attribute__((visibility("default")))
#  define ASST_CALL
typedef pthread_t native_thread_t;
#endif

typedef void* AsstHandle;
typedef uint8_t AsstBool;
typedef uint64_t AsstSize;
typedef int32_t AsstId;
typedef int32_t AsstMsgId;
typedef int32_t AsstTaskId;
typedef int32_t AsstAsyncCallId;
typedef int32_t AsstOptionKey;

typedef void(ASST_CALL* AsstApiCallback)(
    AsstMsgId msg,
    const char* details_json,
    void* custom_arg
);

/* Verified 4x3 RGB PNG (73 bytes) */
static const uint8_t FAKE_PNG[73] = {
    0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0x00, 0x00, 0x0d,
    0x49, 0x48, 0x44, 0x52, 0x00, 0x00, 0x00, 0x04, 0x00, 0x00, 0x00, 0x03,
    0x08, 0x02, 0x00, 0x00, 0x00, 0x3b, 0x96, 0x39, 0x91, 0x00, 0x00, 0x00,
    0x10, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9c, 0x63, 0xe0, 0x12, 0x91, 0x83,
    0x23, 0x06, 0x9c, 0x1c, 0x00, 0x36, 0x0f, 0x02, 0xd1, 0x7e, 0x68, 0x73,
    0xa3, 0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4e, 0x44, 0xae, 0x42, 0x60,
    0x82
};

static const char* FAKE_VERSION = "v6.23.5-fake-native";
static const char* FAKE_UUID = "fake-native-uuid-001";

static int g_fail_png_mode = 0;
static int g_fail_bgr_mode = 0;
static int g_user_dir_set = 0;
static int g_resource_count = 0;
static int g_extras_set = 0;

typedef struct FakeInstance {
    AsstApiCallback callback;
    void* custom_arg;
    int connected;
    volatile int running;
    volatile int stop_requested;
    int has_worker_thread;
    native_thread_t worker_thread;
    int has_connect_thread;
    native_thread_t connect_thread;
    int next_task_id;
    int next_call_id;
    int active_task_count;
    AsstTaskId active_tasks[16];
    char last_task_type[64];
    char last_connect_address[128];
    AsstAsyncCallId pending_connect_call_id;
} FakeInstance;

static void sleep_ms(int ms) {
#if defined(_WIN32)
    Sleep((DWORD)ms);
#else
    usleep((useconds_t)ms * 1000u);
#endif
}

/* Emit a callback using a freshly malloc'd buffer that is IMMEDIATELY
 * clobbered with 'X' and freed upon return. This guarantees that Python's
 * callback copied the string synchronously via ctypes.string_at().
 */
static void emit_ephemeral_callback(FakeInstance* inst, AsstMsgId msg, const char* payload) {
    if (!inst || !inst->callback || !payload) {
        return;
    }
    size_t len = strlen(payload);
    char* tmp = (char*)malloc(len + 1);
    if (!tmp) {
        return;
    }
    memcpy(tmp, payload, len + 1);
    inst->callback(msg, tmp, inst->custom_arg);
    /* Aggressively poison and free immediately after callback returns */
    memset(tmp, 'X', len);
    tmp[len] = '\0';
    free(tmp);
}

static void join_thread(native_thread_t t) {
#if defined(_WIN32)
    WaitForSingleObject(t, INFINITE);
    CloseHandle(t);
#else
    pthread_join(t, NULL);
#endif
}

static void join_connect_thread(FakeInstance* inst) {
    if (inst && inst->has_connect_thread) {
        join_thread(inst->connect_thread);
        inst->has_connect_thread = 0;
    }
}

static void join_worker_thread(FakeInstance* inst) {
    if (inst && inst->has_worker_thread) {
        join_thread(inst->worker_thread);
        inst->has_worker_thread = 0;
    }
}

#if defined(_WIN32)
static DWORD WINAPI connect_thread_proc(LPVOID arg)
#else
static void* connect_thread_proc(void* arg)
#endif
{
    FakeInstance* inst = (FakeInstance*)arg;
    char buf[256];
    sleep_ms(10);

    if (strcmp(inst->last_connect_address, "fail://connect") == 0) {
        inst->connected = 0;
        emit_ephemeral_callback(
            inst,
            2, /* ConnectionInfo */
            "{\"what\":\"ConnectFailed\",\"details\":{\"reason\":\"simulated_native_fail\"}}"
        );
        snprintf(
            buf,
            sizeof(buf),
            "{\"what\":\"Connect\",\"async_call_id\":%d,\"status\":false}",
            (int)inst->pending_connect_call_id
        );
        emit_ephemeral_callback(inst, 4, buf);
    } else {
        inst->connected = 1;
        emit_ephemeral_callback(
            inst,
            2,
            "{\"what\":\"ResolutionGot\",\"details\":{\"width\":1280,\"height\":720}}"
        );
        emit_ephemeral_callback(
            inst,
            2,
            "{\"what\":\"ScreencapInfo\",\"details\":{\"method\":\"FakeNative\",\"cost_ms\":4}}"
        );
        emit_ephemeral_callback(
            inst,
            2,
            "{\"what\":\"UUIDGot\",\"details\":{\"uuid\":\"fake-native-uuid-001\"}}"
        );
        snprintf(
            buf,
            sizeof(buf),
            "{\"what\":\"Connect\",\"async_call_id\":%d,\"status\":true}",
            (int)inst->pending_connect_call_id
        );
        emit_ephemeral_callback(inst, 4, buf);
    }

#if defined(_WIN32)
    return 0;
#else
    return NULL;
#endif
}

#if defined(_WIN32)
static DWORD WINAPI task_thread_proc(LPVOID arg)
#else
static void* task_thread_proc(void* arg)
#endif
{
    FakeInstance* inst = (FakeInstance*)arg;
    int task_id = inst->active_task_count > 0 ? inst->active_tasks[0] : 1;
    char buf[256];

    if (strcmp(inst->last_task_type, "BurstCallbacks") == 0) {
        for (int i = 0; i < 120 && !inst->stop_requested; ++i) {
            snprintf(
                buf,
                sizeof(buf),
                "{\"taskid\":%d,\"index\":%d,\"label\":\"\xe5\x89\xbf\xe7\x81\xad-%d\"}",
                task_id,
                i,
                i
            );
            emit_ephemeral_callback(inst, 20003, buf);
        }
        emit_ephemeral_callback(inst, 10002, "{\"taskchain\":\"BurstCallbacks\"}");
        emit_ephemeral_callback(inst, 3, "{\"taskchain\":\"BurstCallbacks\"}");
        inst->running = 0;
#if defined(_WIN32)
        return 0;
#else
        return NULL;
#endif
    }

    snprintf(
        buf,
        sizeof(buf),
        "{\"taskid\":%d,\"taskchain\":\"%s\"}",
        task_id,
        inst->last_task_type
    );
    emit_ephemeral_callback(inst, 10001, buf);

    /* UTF-8 Chinese text: "剿灭作战-龙门市区" */
    emit_ephemeral_callback(
        inst,
        20001,
        "{\"subtask\":\"\xe5\x89\xbf\xe7\x81\xad\xe4\xbd\x9c\xe6\x88\x98-\xe9\xbe\x99\xe9\x97\xa8\xe5\xb8\x82\xe5\x8c\xba\",\"stage\":\"1-7\"}"
    );

    /* ReportRequest(30000) must be dropped by CtypesBackend */
    emit_ephemeral_callback(
        inst,
        30000,
        "{\"what\":\"ReportRequest\",\"should_be_dropped\":true}"
    );

    sleep_ms(10);

    if (inst->stop_requested) {
        emit_ephemeral_callback(inst, 10004, buf);
    } else {
        emit_ephemeral_callback(inst, 20002, "{\"subtask\":\"Fight\",\"drops\":1}");
        emit_ephemeral_callback(inst, 10002, buf);
    }
    emit_ephemeral_callback(inst, 3, buf);
    inst->running = 0;

#if defined(_WIN32)
    return 0;
#else
    return NULL;
#endif
}

/* -------------------------------------------------------------------------
 * Exported AsstCaller.h C API symbols
 * ------------------------------------------------------------------------- */

ASST_API AsstBool ASST_CALL AsstSetUserDir(const char* path) {
    if (!path || !path[0]) {
        return 0;
    }
    g_user_dir_set = 1;
    return 1;
}

ASST_API AsstBool ASST_CALL AsstLoadResource(const char* path) {
    if (!path || !path[0]) {
        return 0;
    }
    g_resource_count += 1;
    return 1;
}

ASST_API AsstBool ASST_CALL AsstSetStaticOption(AsstOptionKey key, const char* value) {
    if ((key != 1 && key != 2) || !value) {
        return 0;
    }
    return 1;
}

ASST_API AsstHandle ASST_CALL AsstCreateEx(AsstApiCallback callback, void* custom_arg) {
    FakeInstance* inst = (FakeInstance*)calloc(1, sizeof(FakeInstance));
    if (!inst) {
        return NULL;
    }
    inst->callback = callback;
    inst->custom_arg = custom_arg;
    inst->next_task_id = 1;
    inst->next_call_id = 1;
    return (AsstHandle)inst;
}

ASST_API AsstHandle ASST_CALL AsstCreate(void) {
    return AsstCreateEx(NULL, NULL);
}

ASST_API void ASST_CALL AsstDestroy(AsstHandle handle) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst) {
        return;
    }
    inst->stop_requested = 1;
    join_connect_thread(inst);
    join_worker_thread(inst);
    emit_ephemeral_callback(inst, 5, "{\"what\":\"Destroyed\"}");
    free(inst);
}

ASST_API AsstBool ASST_CALL AsstSetInstanceOption(
    AsstHandle handle,
    AsstOptionKey key,
    const char* value
) {
    if (!handle || key < 2 || !value) {
        return 0;
    }
    return 1;
}

ASST_API AsstBool ASST_CALL AsstConnect(
    AsstHandle handle,
    const char* adb_path,
    const char* address,
    const char* config
) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst || !adb_path || !address || !config) {
        return 0;
    }
    inst->connected = 1;
    return 1;
}

ASST_API AsstTaskId ASST_CALL AsstAppendTask(
    AsstHandle handle,
    const char* type,
    const char* params
) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst || !type || !params) {
        return 0;
    }
    if (strcmp(type, "InvalidTask") == 0) {
        return 0;
    }
    AsstTaskId tid = inst->next_task_id++;
    if (inst->active_task_count < 16) {
        inst->active_tasks[inst->active_task_count++] = tid;
    }
    snprintf(inst->last_task_type, sizeof(inst->last_task_type), "%s", type);
    return tid;
}

ASST_API AsstBool ASST_CALL AsstSetTaskParams(
    AsstHandle handle,
    AsstTaskId id,
    const char* params
) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst || id <= 0 || !params) {
        return 0;
    }
    for (int i = 0; i < inst->active_task_count; ++i) {
        if (inst->active_tasks[i] == id) {
            return 1;
        }
    }
    return 0;
}

ASST_API AsstBool ASST_CALL AsstStart(AsstHandle handle) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst) {
        return 0;
    }
    join_worker_thread(inst);
    inst->stop_requested = 0;
    inst->running = 1;
#if defined(_WIN32)
    inst->worker_thread = CreateThread(NULL, 0, task_thread_proc, inst, 0, NULL);
    if (!inst->worker_thread) {
        inst->running = 0;
        return 0;
    }
#else
    if (pthread_create(&inst->worker_thread, NULL, task_thread_proc, inst) != 0) {
        inst->running = 0;
        return 0;
    }
#endif
    inst->has_worker_thread = 1;
    return 1;
}

ASST_API AsstBool ASST_CALL AsstStop(AsstHandle handle) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst) {
        return 0;
    }
    inst->stop_requested = 1;
    join_worker_thread(inst);
    inst->running = 0;
    return 1;
}

ASST_API AsstBool ASST_CALL AsstRunning(AsstHandle handle) {
    FakeInstance* inst = (FakeInstance*)handle;
    return (inst && inst->running) ? 1 : 0;
}

ASST_API AsstBool ASST_CALL AsstConnected(AsstHandle handle) {
    FakeInstance* inst = (FakeInstance*)handle;
    return (inst && inst->connected) ? 1 : 0;
}

ASST_API AsstBool ASST_CALL AsstBackToHome(AsstHandle handle) {
    FakeInstance* inst = (FakeInstance*)handle;
    return inst ? 1 : 0;
}

ASST_API AsstAsyncCallId ASST_CALL AsstAsyncConnect(
    AsstHandle handle,
    const char* adb_path,
    const char* address,
    const char* config,
    AsstBool block
) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst || !adb_path || !address || !config) {
        return 0;
    }
    join_connect_thread(inst);
    AsstAsyncCallId cid = inst->next_call_id++;
    inst->pending_connect_call_id = cid;
    snprintf(inst->last_connect_address, sizeof(inst->last_connect_address), "%s", address);

#if defined(_WIN32)
    inst->connect_thread = CreateThread(NULL, 0, connect_thread_proc, inst, 0, NULL);
    if (!inst->connect_thread) {
        return 0;
    }
#else
    if (pthread_create(&inst->connect_thread, NULL, connect_thread_proc, inst) != 0) {
        return 0;
    }
#endif
    inst->has_connect_thread = 1;
    if (block) {
        join_connect_thread(inst);
    }
    return cid;
}

ASST_API void ASST_CALL AsstSetConnectionExtras(const char* name, const char* config) {
    if (name && config) {
        g_extras_set = 1;
    }
}

ASST_API AsstAsyncCallId ASST_CALL AsstAsyncClick(
    AsstHandle handle,
    int32_t x,
    int32_t y,
    AsstBool block
) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst || x < 0 || y < 0) {
        return 0;
    }
    (void)block;
    return inst->next_call_id++;
}

ASST_API AsstAsyncCallId ASST_CALL AsstAsyncScreencap(AsstHandle handle, AsstBool block) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst) {
        return 0;
    }
    (void)block;
    return inst->next_call_id++;
}

ASST_API AsstSize ASST_CALL AsstGetNullSize(void) {
    return UINT64_MAX;
}

ASST_API AsstSize ASST_CALL AsstGetImage(AsstHandle handle, void* buff, AsstSize buff_size) {
    if (!handle || !buff || g_fail_png_mode || buff_size < sizeof(FAKE_PNG)) {
        return AsstGetNullSize();
    }
    memcpy(buff, FAKE_PNG, sizeof(FAKE_PNG));
    return (AsstSize)sizeof(FAKE_PNG);
}

ASST_API AsstSize ASST_CALL AsstGetImageBgr(AsstHandle handle, void* buff, AsstSize buff_size) {
    const AsstSize bgr_len = 4 * 3 * 3; /* 4x3 BGR24 */
    if (!handle || !buff || g_fail_bgr_mode || buff_size < bgr_len) {
        return AsstGetNullSize();
    }
    memset(buff, 0x42, (size_t)bgr_len);
    return bgr_len;
}

ASST_API AsstSize ASST_CALL AsstGetUUID(AsstHandle handle, char* buff, AsstSize buff_size) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst || !buff || !inst->connected) {
        return AsstGetNullSize();
    }
    size_t len = strlen(FAKE_UUID);
    if (buff_size < len + 1) {
        return AsstGetNullSize();
    }
    memcpy(buff, FAKE_UUID, len + 1);
    return (AsstSize)len;
}

ASST_API AsstSize ASST_CALL AsstGetTasksList(
    AsstHandle handle,
    AsstTaskId* buff,
    AsstSize buff_size
) {
    FakeInstance* inst = (FakeInstance*)handle;
    if (!inst || !buff) {
        return AsstGetNullSize();
    }
    AsstSize count = (AsstSize)inst->active_task_count;
    if (count > buff_size) {
        count = buff_size;
    }
    for (AsstSize i = 0; i < count; ++i) {
        buff[i] = inst->active_tasks[i];
    }
    return count;
}

ASST_API const char* ASST_CALL AsstGetVersion(void) {
    return FAKE_VERSION;
}

ASST_API void ASST_CALL AsstLog(const char* level, const char* message) {
    if (!level || !message) {
        return;
    }
    /* Test control hook allowing test_abi.py to toggle image failure modes */
    if (strcmp(level, "FAKE_CTRL") == 0) {
        if (strcmp(message, "FAIL_PNG") == 0) {
            g_fail_png_mode = 1;
            g_fail_bgr_mode = 0;
        } else if (strcmp(message, "FAIL_BOTH") == 0) {
            g_fail_png_mode = 1;
            g_fail_bgr_mode = 1;
        } else if (strcmp(message, "RESET") == 0) {
            g_fail_png_mode = 0;
            g_fail_bgr_mode = 0;
        }
    }
}
