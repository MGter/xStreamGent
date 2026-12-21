#include "duration.h"

#include <stddef.h>

long parse_duration(const char *s) {
    if (s == NULL || *s == '\0') {
        return -1;
    }
    long total = 0;
    int seen_h = 0, seen_m = 0, seen_s = 0;
    while (*s != '\0') {
        if (*s < '0' || *s > '9') {
            return -1;
        }
        long value = 0;
        while (*s >= '0' && *s <= '9') {
            value = value * 10 + (*s - '0');
            s++;
        }
        int *seen;
        long scale;
        switch (*s) {
        case 'h': seen = &seen_h; scale = 3600; break;
        case 'm': seen = &seen_m; scale = 60; break;
        case 's': seen = &seen_s; scale = 1; break;
        default: return -1;
        }
        if (*seen) {
            return -1;
        }
        *seen = 1;
        total += value * scale;
        s++;
    }
    return total;
}
