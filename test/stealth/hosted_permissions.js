"use strict";

const permissionContexts = ["top", "same-origin", "delegated-cross-origin", "non-delegated-cross-origin"];

async function samplePermissionMedia(camera = false) {
    const policy = document.permissionsPolicy || document.featurePolicy;
    const sample = {origin: location.origin, isolated: crossOriginIsolated,
        policy: Object.fromEntries(["camera", "microphone"].map(name => [name, policy?.allowsFeature(name) ?? null]))};
    if (!navigator.mediaDevices?.getUserMedia) return {...sample, outcome: "unsupported"};
    let stream;
    try {
        stream = await navigator.mediaDevices.getUserMedia({video: camera, audio: true});
        const tracks = stream.getTracks();
        const video = document.createElement("video");
        video.muted = true;
        try {
            if (camera) {
                video.style.cssText = "position:fixed;width:16px;height:16px;left:0;bottom:0";
                document.body.append(video);
                video.srcObject = new MediaStream(stream.getVideoTracks());
                await video.play();
                const canvas = document.createElement("canvas");
                canvas.width = canvas.height = 16;
                const context = canvas.getContext("2d", {willReadFrequently: true});
                for (let tries = 0; tries < 8; tries++) {
                    await new Promise(resolve => setTimeout(resolve, 100));
                    context.drawImage(video, 0, 0, 16, 16);
                    const pixels = context.getImageData(0, 0, 16, 16).data;
                    sample.video = {width: video.videoWidth, height: video.videoHeight,
                        painted: pixels.some((value, index) => index % 4 !== 3 && value !== 0)};
                    if (sample.video.painted) break;
                }
            }
            sample.tracks = tracks.map(track => ({kind: track.kind, id: track.id,
                live: track.readyState === "live", settings: track.getSettings()}));
        } finally {
            video.srcObject = null;
            video.remove();
            tracks.forEach(track => track.stop());
            sample.stopped = tracks.every(track => track.readyState === "ended");
        }
        return {...sample, outcome: "returned"};
    } catch (error) {
        return {...sample, outcome: error.name === "NotAllowedError" ? "denied" : "error", error: error.name};
    } finally {
        stream?.getTracks().forEach(track => track.stop());
    }
}

async function permissionControlFrame(kind) {
    const url = new URL("/permission-control", location.href);
    if (kind.endsWith("cross-origin")) url.hostname = "localhost";
    const nonce = crypto.randomUUID();
    url.hash = new URLSearchParams({nonce, parent: location.origin});
    const frame = document.createElement("iframe");
    frame.hidden = true;
    frame.allow = [`cross-origin-isolated ${url.origin}`,
        ...(kind === "non-delegated-cross-origin" ? [] : [`camera ${url.origin}`, `microphone ${url.origin}`])].join("; ");
    frame.src = url.href;
    const lifecycle = new AbortController();
    let timer;
    try {
        return await new Promise((resolve, reject) => {
            timer = setTimeout(() => reject(new Error(`Permission fixture timed out in ${kind}`)), 8000);
            addEventListener("message", event => {
                if (event.source === frame.contentWindow && event.origin === url.origin && event.data?.nonce === nonce)
                    resolve(event.data.sample);
            }, {signal: lifecycle.signal});
            document.body.append(frame);
        });
    } finally {
        clearTimeout(timer);
        lifecycle.abort();
        frame.remove();
    }
}

async function runHostedPermissionControls(logPermission) {
    for (const context of permissionContexts) {
        try {
            const sample = context === "top" ? await samplePermissionMedia() : await permissionControlFrame(context);
            logPermission("permission-control", {context, ...sample});
        } catch (error) {
            logPermission("permission-control", {context, outcome: "error", error: error.message});
        }
    }
    const sample = await samplePermissionMedia();
    logPermission("permission-control", {context: "top-reacquire", ...sample});
    logPermission("permission-control", {context: "top-camera-and-microphone", ...await samplePermissionMedia(true)});
}

if (location.pathname === "/permission-control") {
    const message = new URLSearchParams(location.hash.slice(1));
    const parentOrigin = message.get("parent");
    if (parent !== self && parentOrigin === `http://127.0.0.1:${location.port}`)
        samplePermissionMedia().then(sample => parent.postMessage({nonce: message.get("nonce"), sample}, parentOrigin));
}
