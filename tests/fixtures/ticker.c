#include <stdlib.h>
#include <unistd.h>

__attribute__((noinline)) long tick(long calls) { return calls + 1; }

__attribute__((noinline)) long tock(long calls) { return calls; }

/* Calls tick() and then tock() once every argv[1] microseconds, with the number of calls so far. */
int main(int argc, char **argv) {
    useconds_t period = argc > 1 ? (useconds_t)atol(argv[1]) : 1000000;
    long calls = 0;

    for (;;) {
        usleep(period);
        calls = tock(tick(calls));
    }
}
