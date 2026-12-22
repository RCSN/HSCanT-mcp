#include <stdio.h>
#include <string.h>
#include "hscant.h"

int main(void)
{
    hscant_device_info_t infos[16];
    size_t count = 0;
    int rc = hscant_list_devices(infos, 16, &count);
    if (rc != HSCANT_OK) {
        printf("list failed: %s\n", hscant_strerror(rc));
        return 1;
    }
    printf("devices: %u\n", (unsigned)count);
    for (size_t i = 0; i < count; i++) {
        const hscant_device_info_t *d = &infos[i];
        printf("[%u] serial: %s\n", (unsigned)i, d->serial);
        printf("    id: %s\n", d->id);
        printf("    product: %s, manufacturer: %s\n", d->product, d->manufacturer);
        printf("    firmware: %s, hardware: %s\n", d->firmware, d->hardware_version);
        printf("    mode: %s, channels: %d, interfaces: %d, features: 0x%08X\n",
               d->mode == HSCANT_MODE_4IF ? "gs_usb_4if" : "gs_usb_1if",
               d->channels, d->interfaces, d->features);
        printf("    path: %s\n", d->path);
        if (d->error) {
            printf("    error: %s\n", hscant_strerror(d->error));
        }
    }
    return 0;
}
