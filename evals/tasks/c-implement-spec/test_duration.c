#include <stdio.h>

#include "duration.h"

static int failures = 0;

static void expect(const char *input, long want) {
    long got = parse_duration(input);
    if (got != want) {
        printf("parse_duration(%s%s%s) = %ld, want %ld\n", input ? "\"" : "",
               input ? input : "NULL", input ? "\"" : "", got, want);
        failures++;
    }
}

int main(void) {
    expect("1h30m", 5400);
    expect("45s", 45);
    expect("2h5s", 7205);
    expect("0s", 0);
    expect("10m1h", 4200);
    expect("1h2m3s", 3723);
    expect("100m", 6000);
    expect(NULL, -1);
    expect("", -1);
    expect("h", -1);
    expect("5", -1);
    expect("5x", -1);
    expect("1h1h", -1);
    expect("1h 30m", -1);
    expect("-5s", -1);
    expect("1hm", -1);
    if (failures == 0) {
        printf("all ok\n");
    }
    return failures == 0 ? 0 : 1;
}
