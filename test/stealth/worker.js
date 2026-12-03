"use strict";
let load = false, previous = performance.now();
self.onmessage = event => { load = !!event.data.load; };
setInterval(() => {
    const now = performance.now(), start = now;
    // Run past the 50 ms period so the load control visibly delays the next tick
    if (load) while (performance.now() - start < 90) Math.sqrt(Math.random());
    self.postMessage({interval_ms: now - previous, load, timer_resolution_sample: performance.now() - start});
    previous = now;
}, 50);
