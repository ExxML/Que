"use strict";
const fs = require("node:fs");
// Headless harness self-test only. These clicks operate the observer's own probes, never Que or physical keys.
const socket = new WebSocket(process.argv[2]), pending = new Map();
const [origin, token] = [process.argv[5], process.argv[6]];
let sequence = 0;
socket.onmessage = event => {
    const value = JSON.parse(event.data), callback = pending.get(value.id);
    if (callback) { pending.delete(value.id); value.error ? callback.reject(new Error(JSON.stringify(value.error))) : callback.resolve(value.result); }
};
function evaluate(expression, userGesture = false) {
    return new Promise((resolve, reject) => {
        const id = ++sequence;
        pending.set(id, {resolve: result => result.exceptionDetails ? reject(new Error(JSON.stringify(result.exceptionDetails))) : resolve(result.result.value), reject});
        socket.send(JSON.stringify({id, method: "Runtime.evaluate", params: {expression, returnByValue: true, awaitPromise: true, userGesture}}));
    });
}
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
async function measureResources(arm) {
    // Node signals every arm once its work ends, so only the action arm differs and the page sends no action traffic
    const finished = new Promise(resolve => { window.resourceArmDone = resolve; });
    const context = window.resourceComparisonAudio;
    const audioStart = context.currentTime;
    const marker = evidence.at(-1).seq, runtime = 550, time = performance.now();
    const animation = [], render = [], network = [];
    let previous = time, active = true;
    const renderContext = document.createElement("canvas").getContext("2d", {willReadFrequently: true});
    function frame(now) {
        if (!active) return;
        animation.push(now - previous);
        previous = now;
        const start = performance.now();
        // Load draws past a 60 Hz frame (16.7 ms) so the control visibly delays animation frames
        for (let index = 0; arm === "load" ? performance.now() - start < 20 : index < 300; index++) {
            renderContext.fillStyle = index % 2 ? "#246" : "#ace";
            renderContext.fillRect(index % 128, (index * 7) % 128, 64, 64);
        }
        renderContext.getImageData(0, 0, 1, 1);
        render.push(performance.now() - start);
        requestAnimationFrame(frame);
    }
    const pause = ms => new Promise(resolve => setTimeout(resolve, ms));
    if (arm === "load") {
        worker.postMessage({load: true});
        $("storage-load").click(); $("memory-load").click();
        await context.suspend();
    }
    requestAnimationFrame(frame);
    const ping = (async () => {
        while (active) {
            const start = performance.now();
            await Promise.all(Array.from({length: arm === "load" ? 16 : 1}, () => api(`/api/ping?probe=${crypto.randomUUID()}`)));
            if (active) network.push(performance.now() - start);
            await pause(60);
        }
    })();
    try {
        await Promise.all([finished, pause(runtime)]);
        // A cold first load round can outlast the runtime; a median needs two samples (race surfaces ping errors)
        while (network.length < 2) await Promise.race([ping, pause(10)]);
    } finally {
        active = false;
        if (arm === "load") {
            worker.postMessage({load: false});
            $("storage-load").click(); $("memory-load").click();
            await context.resume();
        }
        await ping;
    }
    const elapsed = performance.now() - time;
    const rows = evidence.filter(row => row.seq > marker);
    const samples = (type, key) => rows.filter(row => row.type === type).map(row => row.data[key]);
    const center = values => {
        const finite = values.filter(Number.isFinite).sort((a, b) => a - b);
        return finite.length >= 2 ? finite[Math.floor(finite.length / 2)] : null;
    };
    return {animation: center(animation.slice(1)), render: center(render), network: center(network),
        worker: center(samples("worker-timing", "receive_interval_ms")),
        memory: center(samples("memory-sample", "duration")),
        storage: center(samples("storage-sample", "duration")),
        audio: context.state === "running" ? elapsed - (context.currentTime - audioStart) * 1000 : null};
}
async function runActions() {
    // Outside the browser, like Que itself: the page under measurement makes no request for the action
    for (let index = 0; index < 3; index++) {
        const response = await fetch(`${origin}/api/resource-action`, {headers: {"X-Audit-Token": token}, cache: "no-store"});
        if (!response.ok) throw new Error(`Resource action HTTP ${response.status}`);
        if (!(await response.json()).receipt?.startsWith("receipt:")) throw new Error("Missing staged attachment receipt");
        await sleep(110);
    }
}
async function verifySharedAudioRecorder() {
    return evaluate(`(async () => {
        const context = new AudioContext();
        const oscillator = context.createOscillator(), destination = context.createMediaStreamDestination();
        const canvas = document.createElement("canvas");
        const display = canvas.captureStream().getVideoTracks()[0];
        const audio = destination.stream.getAudioTracks()[0];
        await context.resume();
        oscillator.connect(destination);
        oscillator.start();
        captureStream = new MediaStream([display, audio]);
        trackStream(captureStream, "capture");
        try {
            startAudioRecording("display-audio", "control");
            await new Promise(resolve => setTimeout(resolve, 450));
            await stopAudioRecording("display-audio");
            const saved = evidence.findLast(event => event.type === "saved-audio");
            if (saved?.data.display_audio_track !== audio.id || saved?.data.display_track !== display.id
                || saved?.data.kind !== "control" || !saved?.data.sha256 || saved?.attempt !== null)
                throw new Error("The generated shared audio clip was not retained with its paired track identities.");
            return saved.data;
        } finally {
            oscillator.stop();
            captureStream.getTracks().forEach(track => track.stop());
            captureStream = null;
            await context.close();
        }
    })()`, true);
}
async function main() {
    await new Promise((resolve, reject) => {
        socket.onopen = resolve;
        socket.onerror = event => reject(new Error(event.message || "Could not connect to the browser debugger WebSocket", {cause: event.error}));
    });
    // A cold headless profile on a busy runner can take well over ten seconds to boot the page
    let boot, deadline = Date.now() + 60000;
    while (Date.now() < deadline) {
        boot = await evaluate('({url: location.href, state: document.readyState, ready: typeof evidence !== "undefined" && evidence.some(e => e.type === "observer-ready"), errors: typeof evidence === "undefined" ? [] : evidence.filter(e => ["observer-error", "logger-error"].includes(e.type))})');
        if (boot.ready || boot.errors.length) break;
        await sleep(100);
    }
    if (!boot.ready || boot.errors.length) throw new Error(`Observer did not become ready: ${JSON.stringify(boot)}`);
    await evaluate('log("smoke-synthetic-controls", {scope: "observer worker self-test only"}); $("storage-mib").value = "1"; $("storage-probe").click(); $("memory-probe").click(); true');
    let samples;
    for (let index = 0; index < 150; index++) {
        samples = await evaluate('({storage: evidence.filter(e => e.type === "storage-sample").length, memory: evidence.filter(e => e.type === "memory-sample").length, errors: evidence.filter(e => ["observer-error", "probe-error"].includes(e.type))})');
        if (samples.errors.length || samples.storage >= 3 && samples.memory >= 3) break;
        await sleep(100);
    }
    if (samples.errors.length || samples.storage < 3 || samples.memory < 3) throw new Error(JSON.stringify(samples));
    await evaluate(`(async () => {
        const context = new AudioContext(), oscillator = context.createOscillator(), gain = context.createGain();
        gain.gain.value = 0; oscillator.connect(gain).connect(context.destination); oscillator.start();
        await context.resume(); window.resourceComparisonAudio = context; return true;
    })()`, true);
    const schedule = JSON.parse(fs.readFileSync(process.argv[3], "utf8")), batches = [];
    for (const orders of schedule) {
        const batch = [];
        for (const [index, order] of orders.entries()) {
            const arms = ["sham", "action", "load"];
            const ordered = [...arms.slice(index % arms.length), ...arms.slice(0, index % arms.length)];
            if (order === "AB") ordered.unshift("baseline"); else ordered.push("baseline");
            const trial = {order};
            for (const arm of ordered) {
                const measured = evaluate(`(${measureResources})(${JSON.stringify(arm)})`);
                if (arm === "action") await runActions();
                await evaluate("window.resourceArmDone(), true");
                trial[arm] = await measured;
                await sleep(70);
            }
            batch.push(trial);
        }
        batches.push(batch);
        fs.writeFileSync(process.argv[4], JSON.stringify(batches));
    }
    await evaluate("window.resourceComparisonAudio.close().then(() => true)");
    await evaluate('$("storage-stop").click(); $("memory-probe").click(); true');
    let stopped = false;
    for (let index = 0; index < 50; index++) {
        stopped = await evaluate('evidence.some(e => e.type === "storage-stopped") && evidence.some(e => e.type === "memory-stopped")');
        if (stopped) break;
        await sleep(100);
    }
    if (!stopped) throw new Error("Owned probe cleanup did not finish");
    const remaining = await evaluate('(async () => { const names = []; for await (const name of (await navigator.storage.getDirectory()).keys()) names.push(name); return names.filter(name => name.startsWith("que-audit-")); })()');
    if (remaining.length) throw new Error("Owned storage fixture was not removed");
    const sharedAudio = await verifySharedAudioRecorder();
    await evaluate('flush().then(() => true)');
    console.log(JSON.stringify({pass: true, ...samples, owned_storage_removed: true, generated_shared_audio: sharedAudio,
        scope: "headless OPFS, memory and generated audio recorder controls"}));
    socket.close();
}
main().catch(error => { console.error(error); socket.close(); process.exitCode = 1; });
