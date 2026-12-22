#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <windows.h>
#include "hscant.h"

/* Usage: send_receive.exe [serial] [channel] [bitrate] [data_bitrate] */
int main(int argc, char **argv)
{
    const char *serial = argc > 1 ? argv[1] : NULL;
    int channel = argc > 2 ? atoi(argv[2]) : 0;
    uint32_t bitrate = argc > 3 ? (uint32_t)strtoul(argv[3], NULL, 0) : 500000;
    uint32_t data_bitrate = argc > 4 ? (uint32_t)strtoul(argv[4], NULL, 0) : 0;
    int fd = data_bitrate > 0;

    hscant_device_t *dev = NULL;
    int rc = hscant_open(serial, &dev);
    if (rc != HSCANT_OK) {
        printf("open failed: %s\n", hscant_strerror(rc));
        return 1;
    }
    printf("device: %s mode=%s\n", dev ? "opened" : "?", "gs_usb");

    hscant_channel_config_t cfg;
    hscant_channel_config_default(&cfg);
    cfg.bitrate = bitrate;
    cfg.data_bitrate = data_bitrate;
    cfg.fd = fd;
    hscant_timing_t timing;
    rc = hscant_open_channel(dev, channel, &cfg, &timing);
    if (rc != HSCANT_OK) {
        printf("open_channel failed: %s\n", hscant_strerror(rc));
        hscant_close(dev);
        return 1;
    }
    printf("channel %d: bitrate=%u actual=%u sample=%.4f", channel, bitrate,
           timing.actual_bitrate, timing.actual_sample_point);
    if (fd) {
        printf(" data=%u actual=%u", data_bitrate, timing.actual_data_bitrate);
    }
    printf("\n");

    uint8_t data[8] = {0x11, 0x22, 0x33, 0x44};
    hscant_frame_t frame;
    hscant_frame_init(&frame, 0x123, data, sizeof(data),
                      fd ? (HSCANT_FLAG_FD | HSCANT_FLAG_BRS) : 0);
    frame.channel = (uint8_t)channel;
    uint32_t echo_id = 0;
    rc = hscant_send(dev, &frame, &echo_id);
    if (rc != HSCANT_OK) {
        printf("send failed: %s\n", hscant_strerror(rc));
    } else {
        printf("sent id=0x%X dlc=%u echo_id=%u\n", frame.can_id, frame.dlc, echo_id);
    }

    DWORD start = GetTickCount();
    while (GetTickCount() - start < 1000) {
        hscant_frame_t rx;
        rc = hscant_recv(dev, &rx, 100);
        if (rc == HSCANT_ERR_TIMEOUT) continue;
        if (rc != HSCANT_OK) {
            printf("recv failed: %s\n", hscant_strerror(rc));
            break;
        }
        int is_echo = rx.echo_id != 0xFFFFFFFFu;
        printf("%s: ch=%u id=0x%X dlc=%u flags=0x%02X data=", is_echo ? "echo" : "rx",
               rx.channel, rx.can_id, rx.dlc, rx.flags);
        for (int i = 0; i < rx.length; i++) printf("%02X", rx.data[i]);
        printf(" ts=%llu\n", (unsigned long long)rx.timestamp_us);
    }

    hscant_close_channel(dev, channel);
    hscant_close(dev);
    return 0;
}
