#ifndef HSCANT_H
#define HSCANT_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define HSCANT_VERSION_MAJOR 0
#define HSCANT_VERSION_MINOR 1
#define HSCANT_VERSION_PATCH 0

#if defined(_WIN32) && defined(HSCANT_SHARED)
#if defined(HSCANT_BUILD)
#define HSCANT_API __declspec(dllexport)
#else
#define HSCANT_API __declspec(dllimport)
#endif
#else
#define HSCANT_API
#endif

#define HSCANT_MAX_CHANNELS 4
#define HSCANT_MAX_DATA 64

enum {
    HSCANT_OK = 0,
    HSCANT_ERR_INVALID = -1,
    HSCANT_ERR_NOT_FOUND = -2,
    HSCANT_ERR_BUSY = -3,
    HSCANT_ERR_IO = -4,
    HSCANT_ERR_TIMEOUT = -5,
    HSCANT_ERR_UNSUPPORTED = -6,
    HSCANT_ERR_NO_MEMORY = -7,
};

enum {
    HSCANT_MODE_4IF = 0,
    HSCANT_MODE_1IF = 1,
};

enum {
    HSCANT_FLAG_FD = 0x02,
    HSCANT_FLAG_BRS = 0x04,
    HSCANT_FLAG_EXT = 0x08,
    HSCANT_FLAG_RTR = 0x10,
};

typedef struct {
    char id[96];
    char serial[64];
    char product[128];
    char manufacturer[64];
    char firmware[16];
    char hardware_version[16];
    char location[256];
    char path[512];
    int mode;
    int channels;
    int interfaces;
    uint32_t features;
    int error;
} hscant_device_info_t;

typedef struct {
    uint32_t bitrate;
    uint32_t data_bitrate;
    double sample_point;
    double data_sample_point;
    int fd;
    int listen_only;
    int termination;
} hscant_channel_config_t;

typedef struct {
    uint32_t actual_bitrate;
    uint32_t actual_data_bitrate;
    double actual_sample_point;
    double actual_data_sample_point;
    uint32_t nominal_brp;
    uint32_t nominal_tseg1;
    uint32_t nominal_tseg2;
    uint32_t data_brp;
    uint32_t data_tseg1;
    uint32_t data_tseg2;
} hscant_timing_t;

typedef struct {
    uint32_t can_id;
    uint32_t echo_id;
    uint64_t timestamp_us;
    uint8_t dlc;
    uint8_t flags;
    uint8_t channel;
    uint8_t length;
    uint8_t data[HSCANT_MAX_DATA];
} hscant_frame_t;

typedef struct hscant_device hscant_device_t;

HSCANT_API void hscant_channel_config_default(hscant_channel_config_t *config);
HSCANT_API void hscant_frame_init(hscant_frame_t *frame, uint32_t can_id, const void *data, size_t length, uint8_t flags);
HSCANT_API int hscant_list_devices(hscant_device_info_t *infos, size_t max_infos, size_t *count);
HSCANT_API int hscant_open(const char *serial_or_path, hscant_device_t **device);
HSCANT_API void hscant_close(hscant_device_t *device);
HSCANT_API int hscant_open_channel(hscant_device_t *device, int channel, const hscant_channel_config_t *config, hscant_timing_t *timing);
HSCANT_API int hscant_close_channel(hscant_device_t *device, int channel);
HSCANT_API int hscant_send(hscant_device_t *device, const hscant_frame_t *frame, uint32_t *echo_id);
HSCANT_API int hscant_send_frames(hscant_device_t *device, const hscant_frame_t *frames, size_t count, int batch_size, size_t *submitted);
HSCANT_API int hscant_recv(hscant_device_t *device, hscant_frame_t *frame, int timeout_ms);
HSCANT_API int hscant_set_termination(hscant_device_t *device, int channel, int enable);
HSCANT_API int hscant_get_termination(hscant_device_t *device, int channel, int *enabled);
HSCANT_API int hscant_max_batch_frames(hscant_device_t *device);
HSCANT_API const char *hscant_strerror(int error);

#ifdef __cplusplus
}
#endif

#endif
