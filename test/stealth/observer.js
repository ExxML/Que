"use strict";
const $ = id => document.getElementById(id);
const token = location.hash.slice(1);
history.replaceState(null, "", location.pathname + location.search);
const session = crypto.randomUUID();
const evidence = [], queue = [], streams = [], rtcPeers = [];
let evictedEvents = 0;
let seq = 0, attempt = null, lastAttempt = null, busy = false, transportFailed = false;
let manifest, currentSpec, captureStream, microphoneStream, audioContext, analyser;
let generatedStream;
let keyboardLocked = false;
let audioRecording = null;
let preparedAttempt = crypto.randomUUID();
let baseline = null, positive = false, calibrated = false, frameCount = 0, lastFrame = 0;
let lastBeacon = null, beaconChanged = performance.now(), lastSaved = 0, lastFrameSample = 0;
let loopbackLoad = false, workerLoad = false, previousAnimation = performance.now();
let workerTimer = performance.now(), audioSamples = 0;
let registering = false, ending = false, calibrationEpoch = null, calibrationSignature = null, calibrationAttempt = null;
const pendingFrames = new Set();
const captureCanvas = document.createElement("canvas");
const captureContext = captureCanvas.getContext("2d", {willReadFrequently: true});
const workloadCanvas = document.createElement("canvas");
workloadCanvas.width = 256; workloadCanvas.height = 256;
const workloadContext = workloadCanvas.getContext("2d");
const worker = new Worker("/worker.js");

function log(type, data = {}, context = {}) {
    const event = {seq: ++seq, type, data, session, attempt, wall_ms: Date.now(), monotonic_ms: performance.now(), ...context};
    evidence.push(event); queue.push(event);
    if (evidence.length > 20000) { evidence.splice(0, 10000); evictedEvents += 10000; }
    if (queue.length > 100000) {
        transportFailed = true;
        $("status").textContent = "Evidence queue overflow: stop the run; coverage is incomplete.";
    }
    return event;
}
async function api(path, body) {
    const response = await fetch(path, {method: body === undefined ? "GET" : "POST", headers: {
        "X-Audit-Token": token, "Content-Type": "application/json"
    }, body: body === undefined ? undefined : JSON.stringify(body), cache: "no-store"});
    if (!response.ok) throw new Error(`Evidence recorder HTTP ${response.status} ${response.statusText}`.trim());
    return response.json();
}
async function flush() {
    if (busy || registering) return;
    busy = true;
    try {
        // Pause while an attempt registers; the server rejects events naming an unregistered attempt.
        // Send only what is queued now: at 240 Hz the queue never empties, and looping exhausts loopback ports.
        const target = seq;
        while (queue.length && queue[0].seq <= target && !registering) {
            const batch = queue.slice(0, 1000);
            const result = await api("/api/events", {session, events: batch});
            if (result.ack < batch[batch.length - 1].seq) throw new Error("Incomplete acknowledgement");
            queue.splice(0, batch.length);
        }
    } catch (error) {
        if (error instanceof TypeError) {
            // Network failure: keep the queue; the next heartbeat flush resends it and the server dedupes by hash.
            log("logger-retry", {message: error.message});
            $("status").textContent = `Logger retrying after network error (${error.message}); evidence is queued, not lost.`;
        } else {
            transportFailed = true;
            $("status").textContent = `Logger interrupted: ${error.message}. Run cannot pass.`;
        }
    } finally { busy = false; }
}
function onButton(id, action) {
    $(id).addEventListener("click", async () => {
        try { await action(); } catch (error) {
            log("probe-error", {probe: id, name: error.name, message: error.message});
            $("status").textContent = `${id}: ${error.message}`;
            if (id === "begin") $("begin").disabled = false;
        }
    });
}
function specChanged() {
    currentSpec = manifest.scenarios.find(item => item.id === $("scenario").value);
    preparedAttempt = crypto.randomUUID();
    $("input-baseline-option").hidden = !currentSpec.id.startsWith("input.integrity.") && currentSpec.id !== "pointer.ordinary-routing";
    $("input-baseline").checked = false;
    $("probe-markers").hidden = false;
    $("probe-markers").textContent = `Control: QUE-CONTROL-${preparedAttempt}\nMeasured marker: QUE-AUDIT-${preparedAttempt}`;
    $("instructions").textContent = `${currentSpec.action}\n\nCompletion: ${currentSpec.completion}\n\nObserve: ${currentSpec.observations}\n\nProtection: ${currentSpec.protection}\n\nCleanup: ${currentSpec.cleanup}`;
    $("proof").replaceChildren();
    for (const name of currentSpec.proof) {
        const label = document.createElement("label"), field = document.createElement("input");
        label.textContent = name; field.dataset.proof = name; field.placeholder = "receipt:path#sha256 or event:sequence";
        label.append(field); $("proof").append(label);
    }
    $("capture_source").value = currentSpec.proof.includes("frames") && currentSpec.family !== "hosted" ? "monitor" : "none";
    if (currentSpec.family === "statistics") {
        $("browser").value = currentSpec.id.split(".")[1].split("-")[0];
        $("display").value = "single-100"; $("placement").value = "same-monitor";
        $("window_mode").value = "normal"; $("exclusion").value = "true"; $("repeat").value = "1";
    }
}
function config() {
    return {...Object.fromEntries(["browser", "display", "placement", "window_mode", "capture_source", "exclusion", "repeat"].map(key => [key, $(key).value])), cross_origin_isolated: crossOriginIsolated};
}
function editorState() {
    const editor = $("text-testing-area"), selection = document.getSelection();
    const inside = selection?.anchorNode && editor.contains(selection.anchorNode) &&
        selection.focusNode && editor.contains(selection.focusNode);
    return {text: editor.innerText, focusedElement: document.activeElement?.id || document.activeElement?.tagName,
        wheelScroll: $("pointer-wheel-area").scrollTop, editor_selection: inside ? [
        selection.anchorOffset, selection.focusOffset, selection.toString()
    ] : null};
}
async function begin(measuredAction) {
    if (attempt) throw new Error("An interval is already active");
    if (audioRecording) throw new Error("Stop and save setup audio before starting the interval");
    if (!$("confirmed").checked || !$("config-notes").value.trim()) throw new Error("Confirm the physical configuration and record notes first");
    const c = config(), selected = currentSpec;
    const id = `${selected.id}|${c.browser}|${c.display}|${c.placement}|${c.window_mode}|${c.capture_source}|${c.exclusion === "true" ? "True" : "False"}|${c.repeat}`;
    const seconds = Number($("seconds").value);
    const minimumSeconds = measuredAction ? 3 : 5;
    if (!Number.isFinite(seconds) || seconds < minimumSeconds || seconds > 600) throw new Error(`Interval must be ${minimumSeconds}–600 seconds`);
    $("begin").disabled = true; $("review-save").disabled = true; $("scenario").disabled = true;
    $("status").textContent = "Setup countdown: focus the browser input; measurement begins in 5 seconds.";
    if (!measuredAction) await new Promise(resolve => setTimeout(resolve, 5000));
    if (!document.hasFocus() || document.visibilityState !== "visible") throw new Error("Focus the observer before starting");
    if (selected.id.startsWith("input.integrity.")) {
        const editor = $("text-testing-area");
        editor.textContent = /stage-[2345]$/.test(selected.id) ? "Que keyboard fixture." : "";
        editor.focus();
        document.getSelection().collapse(editor, editor.childNodes.length);
        await new Promise(resolve => setTimeout(resolve, 50));
    }
    $("probe-markers").hidden = selected.id === "boundary.camera";
    attempt = preparedAttempt; lastAttempt = attempt; registering = true; ending = false;
    const marker = log("interval-start", {configuration: c, userAgent: navigator.userAgent, hasFocus: document.hasFocus(), ...editorState(),
        visibility: document.visibilityState, fullscreen: document.fullscreenElement?.id || document.fullscreenElement?.tagName || false,
        pointerLock: !!document.pointerLockElement, keyboardLock: keyboardLocked, calibration_epoch: calibrationEpoch,
        display_track: captureStream?.getVideoTracks()[0]?.id, display_audio_track: captureStream?.getAudioTracks()[0]?.id,
        microphone_track: microphoneStream?.getAudioTracks()[0]?.id,
        calibration_signature: calibrationSignature,
        capture: captureStream?.getVideoTracks()[0]?.getSettings(), capture_label: captureStream?.getVideoTracks()[0]?.label,
        cpu_control: workerLoad, network_control: loopbackLoad});
    try {
        await api("/api/begin", {id, session, attempt, start_ms: marker.wall_ms, configuration_confirmed: true,
            configuration_notes: $("config-notes").value, input_baseline: $("input-baseline").checked});
    } catch (error) {
        // A rejected attempt was never registered; un-tag its queued events so later uploads are not rejected too.
        for (const event of queue) if (event.attempt === attempt) event.attempt = null;
        attempt = null; $("scenario").disabled = false;
        throw new Error(`Interval not registered (${error.message}). Check the configuration fields and try again`);
    } finally { registering = false; }
    log("heartbeat", {hasFocus: document.hasFocus(), visibility: document.visibilityState});
    const medium = selected.proof.includes("media_content") &&
        ["microphone", "display-audio"].find(name => selected.id === `boundary.${name}` || selected.id.startsWith(`boundary.${name}.stage-`));
    if (medium) startAudioRecording(medium, "sample");
    $("status").textContent = `MEASURING ${selected.id}: perform the physical action now (${seconds}s).`;
    if (measuredAction) await measuredAction();
    await new Promise(resolve => setTimeout(resolve, seconds * 1000));
    ending = true;
    if (medium && audioRecording?.kind === "sample") await stopAudioRecording(medium);
    await Promise.all([...pendingFrames]);
    const endMarker = log("interval-end", {...editorState(), hasFocus: document.hasFocus(), visibility: document.visibilityState,
        frames: frameCount, calibrated, transportFailed});
    if (transportFailed) log("logger-error", {reason: "Transport interruption occurred"});
    const end = endMarker.wall_ms, finalSeq = seq, finishedAttempt = attempt;
    attempt = null;
    while (busy) await new Promise(resolve => setTimeout(resolve, 50));
    await flush();
    await api("/api/finish", {attempt: finishedAttempt, end_ms: end, final_seq: finalSeq});
    $("status").textContent = `Interval ended (${lastAttempt}). Review evidence and record completion before continuing.`;
    $("review-save").disabled = false;
}
async function review() {
    const proof = Object.fromEntries([...document.querySelectorAll("[data-proof]")].map(input => [input.dataset.proof, input.value.trim()]));
    await api("/api/review", {attempt: lastAttempt, proof, completion: $("completion").value.trim(), review: $("review").value.trim(),
        leaks: $("leaks").value.split("\n").map(value => value.trim()).filter(Boolean), unsupported: $("unsupported").value.trim()});
    $("status").textContent = "Review saved. The runner evaluates completeness and findings separately.";
    $("scenario").disabled = false;
    $("begin").disabled = false;
    for (const id of ["completion", "review", "leaks", "unsupported"]) $(id).value = "";
    document.querySelectorAll("[data-proof]").forEach(field => { field.value = ""; });
    specChanged();
}
function recordRead(kind, items, probeAttempt, startedIn) {
    const marker = `QUE-AUDIT-${probeAttempt}`, control = `QUE-CONTROL-${probeAttempt}`;
    if (startedIn !== attempt || preparedAttempt !== probeAttempt) {
        log("probe-error", {probe: kind, message: "Read crossed a measurement boundary"}, {attempt: startedIn});
        return;
    }
    let controlSeen = false;
    const entries = [];
    for (const item of items) {
        const text = item.text || "", name = item.name || "";
        const matched = [text, name].some(value => value.includes(marker));
        controlSeen ||= [text, name].some(value => value.includes(control));
        const metadata = {...item}; delete metadata.text;
        log(`${kind}-read`, {...metadata, marker: matched ? marker : null, probe_attempt: probeAttempt});
        entries.push(JSON.stringify(metadata));
    }
    log(`${kind}-snapshot`, {probe_attempt: probeAttempt, signature: JSON.stringify(entries.sort()), control: controlSeen});
}
async function readClipboard(formats) {
    const probeAttempt = preparedAttempt, startedIn = attempt, items = [];
    async function collect(type, blob) {
        const bytes = await blob.arrayBuffer();
        const hash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))].map(x => x.toString(16).padStart(2, "0")).join("");
        items.push({format: type, bytes: blob.size, sha256: hash, text: type.startsWith("text/") ? await blob.text() : null});
    }
    if (formats) {
        for (const item of await navigator.clipboard.read())
            for (const type of item.types) await collect(type, await item.getType(type));
    } else await collect("text/plain", new Blob([await navigator.clipboard.readText()]));
    recordRead("clipboard", items, probeAttempt, startedIn);
}
function trackStream(stream, prefix) {
    streams.push(stream);
    for (const track of stream.getTracks()) {
        log(`${prefix}-track`, {kind: track.kind, id: track.id, stream: stream.id, label: track.label, settings: track.getSettings(), capabilities: track.getCapabilities?.()});
        for (const event of ["mute", "unmute", "ended"]) track.addEventListener(event, () => log(`${track.kind === "audio" ? "audio" : prefix}-${event}`, {label: track.label, track: track.id, source: prefix}));
    }
}
function roi(id) {
    const values = $(id).value.split(",").map(Number);
    if (values.length !== 4 || values.some(value => !Number.isInteger(value) || value < 0) || !values[2] || !values[3]) throw new Error("Invalid pixel ROI");
    if (values[0] + values[2] > captureCanvas.width || values[1] + values[3] > captureCanvas.height) throw new Error("ROI exceeds capture dimensions");
    return values;
}
function drawCapture() {
    const video = $("capture-video");
    if (!video.videoWidth) throw new Error("No decoded capture frames");
    captureCanvas.width = video.videoWidth; captureCanvas.height = video.videoHeight;
    captureContext.drawImage(video, 0, 0);
}
function region() { drawCapture(); return captureContext.getImageData(...roi("roi")); }
function difference(first, second) {
    if (first.width !== second.width || first.height !== second.height) throw new Error("Capture geometry changed; recalibrate");
    let changed = 0, black = 0;
    for (let i = 0; i < first.data.length; i += 4) {
        if (Math.max(Math.abs(first.data[i] - second.data[i]), Math.abs(first.data[i+1] - second.data[i+1]), Math.abs(first.data[i+2] - second.data[i+2]), Math.abs(first.data[i+3] - second.data[i+3])) > 0) changed++;
        if (Math.max(second.data[i], second.data[i+1], second.data[i+2]) < 8) black++;
    }
    return {changed_pixels: changed, changed_fraction: changed / (first.width * first.height), black_fraction: black / (first.width * first.height)};
}
function captureSignature() {
    const track = captureStream?.getVideoTracks()[0], settings = track?.getSettings();
    return JSON.stringify({track: track?.id, surface: settings?.displaySurface,
        roi: roi("roi"), beacon: roi("beacon-roi"), width: captureCanvas.width, height: captureCanvas.height, devicePixelRatio,
        viewport: captureStream === generatedStream ? null : [innerWidth, innerHeight, scrollX, scrollY]});
}
async function saveCanvas(canvas, kind, source = {}) {
    const originAttempt = attempt, captured_ms = Date.now(), epoch = calibrationEpoch, calibration_attempt = calibrationAttempt;
    const display_track = canvas === captureCanvas ? captureStream?.getVideoTracks()[0]?.id : null;
    const png = canvas.toDataURL("image/png").split(",")[1];
    const data = await api("/api/frame", {session, attempt: originAttempt, png});
    log("saved-frame", {kind, captured_ms, calibration_epoch: epoch, calibration_attempt, display_track, ...source, ...data}, {attempt: originAttempt});
}
function retainFrame(kind, identity) {
    if (registering || ending) return;
    if (pendingFrames.size >= 16) { log("observer-error", {reason: "Frame evidence backpressure; transient retention incomplete"}); return; }
    const promise = saveCanvas(captureCanvas, kind, identity).catch(error => log("observer-error", {reason: error.message}));
    pendingFrames.add(promise); promise.finally(() => pendingFrames.delete(promise));
}
function captureTick(now, metadata = {}, stream = captureStream) {
    if (!stream?.active || stream !== captureStream) return;
    const next = (time, frame) => captureTick(time, frame, stream);
    if ($("capture-video").requestVideoFrameCallback) $("capture-video").requestVideoFrameCallback(next);
    else requestAnimationFrame(next);
    if (attempt && ending) return;
    frameCount++;
    const interval = now - lastFrameSample; lastFrameSample = now;
    try {
        drawCapture();
        const signature = captureSignature();
        if (baseline && signature !== calibrationSignature) {
            calibrated = false; baseline = null;
            log("observer-error", {reason: "Source, footprint, dimensions or viewport changed; recalibrate"});
        }
        const beacon = captureContext.getImageData(...roi("beacon-roi"));
        if (lastBeacon && difference(lastBeacon, beacon).changed_pixels > 0) beaconChanged = now;
        lastBeacon = beacon;
        if (now - beaconChanged > 3500 && attempt) log("observer-error", {reason: "Frozen/wrong capture or unmapped beacon", gap_ms: now - beaconChanged});
        const identity = {decoded: frameCount, presented_frames: metadata.presentedFrames,
            mediaTime: metadata.mediaTime ?? $("capture-video").currentTime, width: captureCanvas.width, height: captureCanvas.height,
            roi: roi("roi"), calibration_epoch: calibrationEpoch, calibration_signature: signature, display_track: stream.getVideoTracks()[0].id,
            calibration_attempt: calibrationAttempt,
        };
        const frame = log("capture-frame", {...identity, interval_ms: interval, beacon_age_ms: now - beaconChanged,
            callback: $("capture-video").requestVideoFrameCallback ? "video" : "animation"});
        if (baseline) {
            const delta = difference(baseline, captureContext.getImageData(...identity.roi));
            log("capture-difference", {...identity, ...delta, frame_seq: frame.seq, calibrated: calibrated && calibrationAttempt === attempt});
            if (attempt && (delta.changed_pixels > 0 || now - lastSaved > 1000)) {
                lastSaved = now; retainFrame(delta.changed_pixels ? "changed-display" : "display", {...identity, frame_seq: frame.seq});
            }
        }
        lastFrame = now;
    } catch (error) { calibrated = false; log("observer-error", {reason: error.message}); }
}
function audioTick() {
    if (!analyser) return;
    const track = microphoneStream?.getAudioTracks()[0];
    const data = new Float32Array(analyser.fftSize); analyser.getFloatTimeDomainData(data);
    let sum = 0; for (const value of data) sum += value * value;
    log("audio-sample", {rms: Math.sqrt(sum / data.length), contextTime: audioContext.currentTime, state: audioContext.state,
        track: track?.id, muted: track?.muted, live: track?.readyState === "live",
        output: audioContext.getOutputTimestamp?.(), baseLatency: audioContext.baseLatency, outputLatency: audioContext.outputLatency, sample: ++audioSamples});
}
function audioTracks(medium) {
    const stream = medium === "microphone" ? microphoneStream : captureStream;
    return {track: stream?.getAudioTracks()[0], display: medium === "display-audio" ? stream?.getVideoTracks()[0] : null};
}
function startAudioRecording(medium, kind) {
    const {track, display} = audioTracks(medium);
    if (!track || track.muted || track.readyState !== "live" || !window.MediaRecorder || audioRecording) {
        log("probe-error", {probe: `${medium}-recording`, message: "No available live audio track or recorder"});
        return;
    }
    const recorder = new MediaRecorder(new MediaStream([track])), chunks = [];
    const started_ms = Date.now(), originAttempt = attempt, probe_attempt = preparedAttempt;
    const complete = new Promise((resolve, reject) => {
        recorder.ondataavailable = event => { if (event.data.size) chunks.push(event.data); };
        recorder.onstop = () => resolve(new Blob(chunks, {type: recorder.mimeType}));
        recorder.onerror = event => reject(event.error);
    });
    recorder.start();
    audioRecording = {recorder, complete, kind, medium, started_ms, originAttempt, probe_attempt, track, display};
}
async function stopAudioRecording(medium) {
    const record = audioRecording;
    if (record?.medium !== medium) throw new Error(`Start the requested ${medium} recording first`);
    audioRecording = null;
    try {
        const captured_ms = Date.now();
        if (record.recorder.state !== "inactive") record.recorder.stop();
        const clip = await record.complete;
        const {track, display} = audioTracks(medium);
        if (track !== record.track || track.muted || track.readyState !== "live" || display !== record.display)
            throw new Error("Recorded audio source was lost or replaced");
        if (!clip.size || clip.size > 8 * 1024 * 1024) throw new Error("Missing audio or exceeds the retention limit");
        if (record.originAttempt !== attempt || record.probe_attempt !== preparedAttempt) throw new Error("Recording crossed its measurement boundary");
        const encoded = await new Promise((resolve, reject) => {
            const reader = new FileReader();
            reader.onload = () => resolve(reader.result.split(",")[1]); reader.onerror = reject;
            reader.readAsDataURL(clip);
        });
        const artifact = await api("/api/audio", {session, attempt, encoded, mime: clip.type});
        const source = medium === "microphone" ? {microphone_track: track.id} : {display_audio_track: track.id, display_track: display?.id};
        log("saved-audio", {kind: record.kind, probe_attempt: record.probe_attempt, ...source,
            started_ms: record.started_ms, captured_ms, ...artifact}, {attempt: record.originAttempt});
    } catch (error) { log("probe-error", {probe: `${medium}-recording`, message: error.message}); }
}
async function webRTC() {
    if (!microphoneStream) throw new Error("Acquire microphone first");
    const left = new RTCPeerConnection({iceServers: []}), right = new RTCPeerConnection({iceServers: []});
    rtcPeers.push(left, right);
    left.onicecandidate = event => { if (event.candidate) right.addIceCandidate(event.candidate).catch(error => log("rtc-error", {name: error.name})); };
    right.onicecandidate = event => { if (event.candidate) left.addIceCandidate(event.candidate).catch(error => log("rtc-error", {name: error.name})); };
    microphoneStream.getTracks().forEach(track => left.addTrack(track, microphoneStream));
    await left.setLocalDescription(await left.createOffer()); await right.setRemoteDescription(left.localDescription);
    await right.setLocalDescription(await right.createAnswer()); await left.setRemoteDescription(right.localDescription);
    log("rtc-start", {scope: "owned local peer pair, no external ICE servers"});
}
async function capabilities() {
    const features = {getDisplayMedia: !!navigator.mediaDevices?.getDisplayMedia, getUserMedia: !!navigator.mediaDevices?.getUserMedia,
        directory: !!window.showDirectoryPicker, clipboard: !!navigator.clipboard?.readText, keyboardLock: !!navigator.keyboard?.lock,
        pointerLock: !!document.body.requestPointerLock, fullscreen: document.fullscreenEnabled,
        videoFrameCallback: !!HTMLVideoElement.prototype.requestVideoFrameCallback,
        sharedArrayBuffer: typeof SharedArrayBuffer !== "undefined", crossOriginIsolated,
        networkInformation: !!navigator.connection, serviceWorker: !!navigator.serviceWorker,
        bluetooth: !!navigator.bluetooth, usb: !!navigator.usb, serial: !!navigator.serial, hid: !!navigator.hid,
        geolocation: !!navigator.geolocation, midi: !!navigator.requestMIDIAccess, sensors: "Accelerometer" in window,
        screenDetails: !!window.getScreenDetails, localFonts: !!window.queryLocalFonts, presentation: !!navigator.presentation,
        userAgent: navigator.userAgent, platform: navigator.platform, hardwareConcurrency: navigator.hardwareConcurrency,
        language: navigator.language, devicePixelRatio, screen: {width: screen.width, height: screen.height}, permissions: {}};
    for (const name of ["camera", "microphone", "clipboard-read", "geolocation", "notifications", "midi", "local-network-access", "local-network", "loopback-network", "window-management", "idle-detection", "compute-pressure"]) {
        try {
            const permission = await navigator.permissions.query({name});
            features.permissions[name] = permission.state;
            permission.addEventListener("change", () => log("permission-change", {name, state: permission.state}));
        }
        catch { features.permissions[name] = "unsupported query"; }
    }
    if (navigator.userAgentData?.getHighEntropyValues) features.uaData = await navigator.userAgentData.getHighEntropyValues(["fullVersionList", "platformVersion", "architecture"]);
    $("capabilities").textContent = JSON.stringify(features, null, 2); log("capabilities", features);
}
for (const name of ["keydown", "keyup", "keypress", "beforeinput", "input", "compositionstart", "compositionupdate", "compositionend",
    "selectionchange", "pointermove", "pointerenter", "pointerleave", "pointerover", "pointerout", "pointerdown", "pointerup", "pointercancel",
    "gotpointercapture", "lostpointercapture", "click", "dblclick", "contextmenu", "wheel", "touchstart", "touchend", "touchmove", "touchcancel"]) {
    document.addEventListener(name, event => log(name, {key: event.key, code: event.code, repeat: event.repeat, isTrusted: event.isTrusted,
        ctrl: event.ctrlKey, alt: event.altKey, shift: event.shiftKey, meta: event.metaKey, altGraph: event.getModifierState?.("AltGraph"), capsLock: event.getModifierState?.("CapsLock"),
        modifier_probe_attempt: preparedAttempt,
        inputType: event.inputType, data: event.data, composing: event.isComposing, x: event.clientX, y: event.clientY,
        movementX: event.movementX, movementY: event.movementY, pointer: event.pointerId,
        captured: event.pointerId === undefined ? undefined : event.target.hasPointerCapture?.(event.pointerId), locked: !!document.pointerLockElement,
        button: event.button, buttons: event.buttons, deltaX: event.deltaX, deltaY: event.deltaY, deltaMode: event.deltaMode, target: event.target.id || event.target.tagName,
        editor: $("text-testing-area").contains(event.target) || name === "selectionchange" && document.activeElement === $("text-testing-area"),
        editor_selection: name === "selectionchange" ? editorState().editor_selection : undefined,
        text: name === "input" ? $("text-testing-area").textContent : undefined}), {capture: true, passive: true});
}
for (const name of ["dragstart", "dragenter", "dragover", "dragleave", "drop", "dragend"]) {
    document.addEventListener(name, event => {
        const control = `QUE-CONTROL-${preparedAttempt}`;
        const action = `QUE-AUDIT-${preparedAttempt}`;
        const text = name === "drop" ? event.dataTransfer?.getData("text/plain") : undefined;
        log(name, {isTrusted: event.isTrusted, probe_attempt: preparedAttempt,
            types: Array.from(event.dataTransfer?.types || []),
            control_marker: text?.includes(control) ? control : undefined,
            action_marker: text?.includes(action) ? action : undefined});
        if (currentSpec?.id === "pointer.selection-drag" && $("text-testing-area").contains(event.target)
            && ["dragover", "drop"].includes(name)) event.preventDefault();
    }, {capture: true});
}
for (const name of ["focus", "blur", "resize", "pagehide"]) window.addEventListener(name, () => log(name, {hasFocus: document.hasFocus(), width: innerWidth, height: innerHeight}));
for (const name of ["focusin", "focusout"]) document.addEventListener(name, event => log(name, {
    target: event.target.id || event.target.tagName, isTrusted: event.isTrusted,
}));
window.visualViewport?.addEventListener("resize", () => log("viewport-resize", {
    width: window.visualViewport.width, height: window.visualViewport.height, scale: window.visualViewport.scale,
}));
document.addEventListener("visibilitychange", () => log("visibilitychange", {state: document.visibilityState}));
document.addEventListener("fullscreenchange", () => {
    const element = document.fullscreenElement;
    if (!element) keyboardLocked = false;
    log(element ? "fullscreen-enter" : "fullscreen-exit", {element: element?.id || element?.tagName});
});
document.addEventListener("pointerlockchange", () => log(document.pointerLockElement ? "pointerlock-acquired" : "pointerlock-lost"));
window.addEventListener("error", event => log("observer-error", {message: event.message}));
window.addEventListener("unhandledrejection", event => log("observer-error", {message: String(event.reason)}));
navigator.mediaDevices?.addEventListener("devicechange", () => log("devicechange"));
$("text-testing-area").addEventListener("pointerdown", event => { if (event.shiftKey) event.target.setPointerCapture(event.pointerId); });
worker.onmessage = event => {
    const now = performance.now();
    if (event.data.load && now - workerTimer > 0) log("resource-control", {control: "cpu-control", active: true});
    log("worker-timing", {...event.data, receive_interval_ms: now - workerTimer}); workerTimer = now;
};
// The logger's own uploads are excluded; logging them re-triggers an upload and loops forever.
try { new PerformanceObserver(list => { for (const item of list.getEntries()) if (new URL(item.name).pathname !== "/api/events") log("resource", {name: item.name, initiatorType: item.initiatorType, duration: item.duration, transferSize: item.transferSize}); }).observe({type: "resource", buffered: true}); } catch (error) { log("unsupported", {probe: "resource timing", name: error.name}); }
try { new PerformanceObserver(list => { for (const item of list.getEntries()) log("longtask", {duration: item.duration}); }).observe({type: "longtask"}); } catch { log("unsupported", {probe: "longtask"}); }
function animation(now) {
    if (manifest?.hosted_controls) return;
    log("animation", {interval_ms: now - previousAnimation}); previousAnimation = now; requestAnimationFrame(animation);
}
requestAnimationFrame(animation);
let previousTimer = performance.now();
setInterval(() => { const now = performance.now(); log("heartbeat", {hasFocus: document.hasFocus(), visibility: document.visibilityState,
    timer_delay_ms: now - previousTimer - 1000, capture_age_ms: lastFrame ? now - lastFrame : null, network: navigator.connection ? {rtt: navigator.connection.rtt, downlink: navigator.connection.downlink, type: navigator.connection.effectiveType} : null});
    previousTimer = now; $("events").textContent = evidence.slice(-25).map(event => `${event.seq} ${event.type} ${JSON.stringify(event.data)}`).join("\n");
    $("beacon").style.background = Math.floor(now / 1000) % 2 ? "#ff00ff" : "#00ff00";
    if (captureStream && attempt && now - lastFrame > 3500) log("observer-error", {reason: "Capture frame timeout"}); flush(); }, 1000);
setInterval(audioTick, 100);
setInterval(() => {
    const start = performance.now();
    for (let i = 0; i < 300; i++) { workloadContext.fillStyle = i % 2 ? "#246" : "#ace"; workloadContext.fillRect(i % 128, (i * 7) % 128, 64, 64); }
    workloadContext.getImageData(0, 0, 1, 1);
    log("render-workload", {duration: performance.now() - start, rectangles: 300});
}, 1000);
setInterval(async () => {
    if (attempt) await probeOwnedEndpoint();
}, 1000);
setInterval(async () => { for (const peer of rtcPeers) { const stats = await peer.getStats(); stats.forEach(item => { if (["inbound-rtp", "outbound-rtp", "media-source", "candidate-pair"].includes(item.type)) log("webrtc-stats", item); }); } }, 1000);
setInterval(async () => {
    if (!loopbackLoad) return;
    for (let i = 0; i < 10; i++) await api("/api/ping");
    log("resource-control", {control: "network-control", active: true, requests: 10});
}, 250);
onButton("begin", begin); onButton("review-save", review);
async function useCapture(stream) {
    const video = $("capture-video");
    if (captureStream) {
        log("capture-replaced", {previous: captureStream.getVideoTracks()[0]?.id, next: stream.getVideoTracks()[0]?.id});
        captureStream.getTracks().forEach(track => track.stop());
    }
    captureStream = stream; baseline = null; calibrated = false; calibrationEpoch = null; calibrationAttempt = null;
    beaconChanged = performance.now(); lastBeacon = null; lastFrameSample = 0; lastSaved = 0;
    trackStream(stream, "capture"); video.srcObject = stream; await video.play();
    const next = (now, metadata) => captureTick(now, metadata, stream);
    if (video.requestVideoFrameCallback) video.requestVideoFrameCallback(next); else requestAnimationFrame(next);
}
onButton("capture", async () => useCapture(await navigator.mediaDevices.getDisplayMedia({video: {frameRate: {ideal: 60}}, audio: true})));
onButton("mic", async () => { microphoneStream = await navigator.mediaDevices.getUserMedia({audio: {echoCancellation: false, noiseSuppression: false, autoGainControl: false}}); trackStream(microphoneStream, "microphone"); audioContext = new AudioContext(); analyser = audioContext.createAnalyser(); analyser.fftSize = 2048; audioContext.createMediaStreamSource(microphoneStream).connect(analyser); await audioContext.resume(); });
for (const [prefix, medium] of [["mic", "microphone"], ["display-audio", "display-audio"]]) {
    for (const stage of ["baseline", "control"]) onButton(`${prefix}-${stage}`, () => {
        if (attempt) throw new Error("Record setup audio before measuring");
        startAudioRecording(medium, stage);
    });
    onButton(`${prefix}-save`, () => {
        if (attempt) throw new Error("The measured sample saves when the interval ends");
        return stopAudioRecording(medium);
    });
}
onButton("camera", async () => { const stream = await navigator.mediaDevices.getUserMedia({video: true}); trackStream(stream, "camera"); $("camera-video").srcObject = stream; await $("camera-video").play(); });
onButton("devices", async () => log("devices", {devices: (await navigator.mediaDevices.enumerateDevices()).map(device => device.toJSON())}));
onButton("stop-media", async () => { streams.forEach(stream => stream.getTracks().forEach(track => track.stop())); rtcPeers.forEach(peer => peer.close()); rtcPeers.length = 0; analyser = null; if (audioContext) await audioContext.close(); log("media-stopped"); });
onButton("fullscreen", () => document.documentElement.requestFullscreen());
onButton("video-fullscreen", () => $("capture-video").requestFullscreen());
onButton("pointer-lock", () => $("text-testing-area").requestPointerLock());
onButton("keyboard-lock", async () => {
    await navigator.keyboard.lock();
    keyboardLocked = true;
    log("keyboard-lock-acquired");
});
onButton("rtc", webRTC);
onButton("clipboard", () => readClipboard(false));
onButton("clipboard-formats", () => readClipboard(true));
let permittedDirectory = null, directoryBusy = false;
async function readDirectory() {
    if (!permittedDirectory || directoryBusy) return;
    directoryBusy = true;
    const probeAttempt = preparedAttempt, startedIn = attempt, items = [];
    let count = 0;
    async function visit(directory, prefix = "", depth = 0) {
        if (depth > 16) throw new Error("Directory depth exceeds recorded coverage; split the fixture");
        for await (const [name, handle] of directory.entries()) {
            if (++count > 512) throw new Error("Directory entry budget exceeded; split the fixture and repeat");
            const relative = prefix + name;
            if (handle.kind === "directory") { await visit(handle, relative + "/", depth + 1); continue; }
            const file = await handle.getFile();
            const bytes = await file.slice(0, 65536).arrayBuffer();
            const hash = [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))].map(x => x.toString(16).padStart(2, "0")).join("");
            items.push({name: relative, bytes: file.size, lastModified: file.lastModified, sha256: hash, hash_scope: "first 65536 bytes", hashed_bytes: bytes.byteLength,
                text: file.size < 65536 && name !== "config.json" ? await file.text() : null,
                retention: name === "config.json" ? "metadata/hash only; do not export encrypted credentials" : "synthetic fixture"});
        }
    }
    try { await visit(permittedDirectory); recordRead("directory", items, probeAttempt, startedIn); } finally { directoryBusy = false; }
}
onButton("directory", async () => {
    const directory = await window.showDirectoryPicker({mode: "read"});
    const marker = await (await directory.getFileHandle(".que-audit-fixture")).getFile();
    if ((await marker.text()).trim() !== "Synthetic Que audit directory") throw new Error("Select the staged synthetic fixture/data directory only");
    permittedDirectory = directory; await readDirectory();
});
setInterval(() => { if (attempt && permittedDirectory) readDirectory().catch(error => log("probe-error", {probe: "directory", message: error.message})); }, 3000);

onButton("speak", () => speechSynthesis.speak(new SpeechSynthesisUtterance("The green robot counts nine moons.")));
async function saveCamera(stage) {
    if ((stage === "sample") !== Boolean(attempt)) throw new Error("Save the baseline and control before measuring, and the sample during the interval");
    const video = $("camera-video"), track = video.srcObject?.getVideoTracks()[0];
    if (!track || track.readyState !== "live" || track.muted || !video.videoWidth) throw new Error("A live camera frame is required");
    const canvas = document.createElement("canvas");
    canvas.width = video.videoWidth; canvas.height = video.videoHeight;
    canvas.getContext("2d").drawImage(video, 0, 0);
    await saveCanvas(canvas, "camera", {stage, probe_attempt: preparedAttempt, camera_track: track.id});
}
onButton("camera-baseline", () => saveCamera("baseline"));
onButton("camera-control", () => saveCamera("control"));
onButton("camera-frame", () => saveCamera("sample"));
async function probeOwnedEndpoint() {
    const owner = attempt, start = performance.now();
    const path = "/api/ping?observation=" + crypto.randomUUID();
    const result = await api(path);
    if (attempt === owner) log("owned-endpoint", {duration: performance.now() - start, url: new URL(path, location.href).href, ...result});
}
onButton("ping", probeOwnedEndpoint);
async function captureBaseline() {
    if (attempt || registering) throw new Error("Calibrate before the interval");
    baseline = region(); positive = false; calibrated = false; calibrationEpoch = crypto.randomUUID(); calibrationSignature = captureSignature(); calibrationAttempt = preparedAttempt;
    log("capture-baseline", {roi: roi("roi"), beacon: roi("beacon-roi"), calibration_epoch: calibrationEpoch,
        calibration_attempt: calibrationAttempt, display_track: captureStream.getVideoTracks()[0].id, signature: calibrationSignature});
    await saveCanvas(captureCanvas, "baseline");
}
onButton("baseline", captureBaseline);
onButton("dom-control", () => { $("pattern").classList.toggle("positive-control"); log("dom-control", {visible: $("pattern").classList.contains("positive-control")}); });
async function capturePositive(control) {
    if (attempt || !baseline || calibrationAttempt !== preparedAttempt || captureSignature() !== calibrationSignature) throw new Error("Save a current unobstructed baseline first");
    const image = region(), delta = difference(baseline, image);
    const magenta = (pixels, index) => pixels[index] >= 210 && pixels[index + 1] <= 45 && pixels[index + 2] >= 210;
    let control_pixels = 0;
    for (let index = 0; index < image.data.length; index += 4)
        if (magenta(image.data, index) && !magenta(baseline.data, index)) control_pixels++;
    positive = control_pixels >= 16;
    log("capture-positive", {...delta, positive, control_pixels, calibration_epoch: calibrationEpoch, calibration_attempt: calibrationAttempt, control});
    await saveCanvas(captureCanvas, "positive-control");
    if (!positive) throw new Error("Control not detected; use a DOM control for isolated tab/window capture and a native control for monitor capture");
}
onButton("positive", () => capturePositive($("pattern").classList.contains("positive-control") ? "DOM" : "native"));
async function captureNegative() {
    if (attempt || !positive || calibrationAttempt !== preparedAttempt || captureSignature() !== calibrationSignature) throw new Error("Detect a positive control in the current path first");
    const startSequence = seq, epoch = calibrationEpoch;
    const deadline = performance.now() + 6000;
    let frames;
    do {
        await new Promise(resolve => setTimeout(resolve, 125));
        frames = evidence.filter(e => e.seq > startSequence && e.type === "capture-difference" && e.data.calibration_epoch === epoch);
    } while (frames.length < 10 && frames.every(e => e.data.changed_pixels === 0) && performance.now() < deadline && epoch === calibrationEpoch);
    calibrated = epoch === calibrationEpoch && calibrationAttempt === preparedAttempt && captureSignature() === calibrationSignature && frames.length >= 10 && frames.every(e => e.data.changed_pixels === 0) && performance.now() - beaconChanged < 3500;
    log("capture-calibration", {calibrated, stable_frames: frames.length, calibration_epoch: calibrationEpoch, calibration_attempt: calibrationAttempt});
    await saveCanvas(captureCanvas, "restored-negative-control");
    if (!calibrated) throw new Error("Need ten identical baseline frames and a live beacon; inspect noise or mapping instead of relaxing the detector");
}
onButton("negative", captureNegative);
onButton("cpu-load", () => { workerLoad = !workerLoad; worker.postMessage({load: workerLoad}); log("cpu-control", {active: workerLoad}); });
onButton("network-load", () => { loopbackLoad = !loopbackLoad; log("network-control", {active: loopbackLoad, scope: "owned loopback only"}); });
onButton("download", () => { const url = URL.createObjectURL(new Blob([JSON.stringify({session, evidence, evicted_from_memory: evictedEvents, complete_timeline: "Use the durable browser/session.jsonl in the run directory; this download is a bounded recent window"}, null, 2)], {type: "application/json"})); const link = document.createElement("a"); link.href = url; link.download = `que-browser-${session}.json`; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000); });
async function runHostedControls() {
    const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
    const catalog = document.createElement("iframe");
    catalog.hidden = true;
    const loaded = new Promise(resolve => catalog.addEventListener("load", resolve, {once: true}));
    catalog.src = "/manual-catalog"; document.body.append(catalog);
    await loaded;
    log("manual-catalog", {cases: catalog.contentWindow.StealthLab.catalog});
    catalog.remove();
    if (manifest.hosted_controls.includes("clean")) {
        window.focus();
        await runHostedPermissionControls(log);
    }
    const fixture = document.createElement("canvas"); fixture.width = 96; fixture.height = 32;
    const ctx = fixture.getContext("2d");
    let color = "#246", tick = 0;
    const draw = () => {
        ctx.fillStyle = color; ctx.fillRect(0, 0, 64, 32);
        ctx.fillStyle = tick++ % 2 ? "#fff" : "#000"; ctx.fillRect(64, 0, 32, 32);
    };
    draw();
    $("roi").value = "0,0,64,32"; $("beacon-roi").value = "64,0,32,32";
    const timer = setInterval(draw, 125);
    addEventListener("pagehide", () => clearInterval(timer), {once: true});
    generatedStream = fixture.captureStream(15);
    await useCapture(generatedStream);
    log("fixture-media", {source: "generated canvas", width: 96, height: 32});
    window.focus();  // Headless Firefox never activates its window on its own
    await delay(500);
    for (const condition of manifest.hosted_controls) {
        $("scenario").value = `detector.${condition}`; specChanged();
        $("text-testing-area").textContent = "";
        $("confirmed").checked = true; $("config-notes").value = "Headless browser with synthetic page input";
        $("seconds").value = "3";
        color = "#246"; await delay(350);
        await captureBaseline();
        color = "#ff00ff"; await delay(350);
        await capturePositive("generated canvas");
        color = "#246"; await delay(350);
        await captureNegative();
        window.focus();
        let action;
        await begin(async () => {
            action = await api(`/api/fixture?attempt=${attempt}`);
            log("fixture-action", action);
            if (condition === "exposed") {
                const field = $("text-testing-area");
                field.textContent = `QUE-AUDIT-${attempt}`;
                field.dispatchEvent(new InputEvent("input", {bubbles: true, data: field.textContent}));
                const afterInput = seq, deadline = performance.now() + 2000;
                color = "#e94"; draw();
                while (!evidence.some(event => event.seq > afterInput && event.attempt === attempt
                    && event.type === "capture-difference" && event.data.changed_pixels > 0)) {
                    if (performance.now() >= deadline) throw new Error("The browser did not decode the deliberate exposure frame");
                    await delay(25);
                }
                color = "#246"; draw();
            }
            if (condition === "interrupted") {
                await delay(350);
                log("fixture-interrupt", {reason: "Harness terminates browser before interval end"});
                while (busy) await delay(25);
                await flush();
                // The host terminates this browser after seeing the durable marker.
                await new Promise(() => {});
            }
        });
        $("proof").querySelector("[data-proof=baseline]").value = "event:" + evidence.findLast(e => e.type === "capture-baseline").seq;
        $("proof").querySelector("[data-proof=positive_control]").value = "event:" + evidence.findLast(e => e.type === "capture-positive").seq;
        $("proof").querySelector("[data-proof=frames]").value = "event:" + evidence.findLast(e => e.type === "capture-frame" && e.attempt === lastAttempt).seq;
        $("proof").querySelector("[data-proof=operation_trace]").value = action.receipt;
        $("completion").value = action.receipt; $("review").value = "Staged offscreen Que completed the registered synthetic action";
        await review();
    }
    log("fixture-complete");
    while (busy) await delay(25);
    await flush();
}
(async () => {
    manifest = await api("/api/manifest");
    for (const item of manifest.scenarios) { const option = document.createElement("option"); option.value = item.id; option.textContent = item.id; $("scenario").append(option); }
    const browser = new URLSearchParams(location.search).get("browser"); if (browser) $("browser").value = browser;
    $("scenario").addEventListener("change", specChanged); specChanged(); await capabilities();
    if (navigator.serviceWorker) {
        navigator.serviceWorker.addEventListener("message", event => log("service-worker", event.data));
        navigator.serviceWorker.register("/sw.js").then(() => navigator.serviceWorker.ready)
            .then(() => log("service-worker-ready", {controlled: !!navigator.serviceWorker.controller}))
            .catch(error => log("probe-error", {probe: "service-worker", message: error.message}));
    } else log("unsupported", {probe: "service-worker"});
    installResearchProbes(log, onButton, () => ({attempt, audioContext, microphoneStream}));
    log("observer-ready"); $("status").textContent = "Observer ready. Set up the selected scenario, then start measurement.";
    if (manifest.hosted_controls) await runHostedControls();
})().catch(error => { log("logger-error", {message: error.message}); $("status").textContent = error.message; });
