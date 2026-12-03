void (async () => {
    const mic = {status: "starting", phase: 0, samples: [], events: []};
    window.captureAuditMic = mic;
    if (!navigator.mediaDevices?.getUserMedia) { mic.status = "unsupported"; return; }
    try {
        const stream = await navigator.mediaDevices.getUserMedia({audio: {
            echoCancellation: false, noiseSuppression: false, autoGainControl: false,
        }, video: false});
        const [track] = stream.getAudioTracks();
        mic.track = track;
        const context = new AudioContext();
        const source = context.createMediaStreamSource(stream), analyser = context.createAnalyser();
        analyser.fftSize = 4096;
        source.connect(analyser);
        await context.resume();
        const wave = new Float32Array(analyser.fftSize), spectrum = new Float32Array(analyser.frequencyBinCount);
        for (const event of ["mute", "unmute", "ended"]) {
            track.addEventListener(event, () => mic.events.push({phase: mic.phase, event}));
        }
        mic.status = "live";
        mic.timer = setInterval(() => {
            if (mic.phase < 80 || mic.phase > 82) return;
            analyser.getFloatTimeDomainData(wave);
            analyser.getFloatFrequencyData(spectrum);
            let total = 0, tone = 0;
            for (let index = 1; index < spectrum.length; index++) {
                const energy = 10 ** (spectrum[index] / 10);
                total += energy;
                if (Math.abs(index * context.sampleRate / analyser.fftSize - 440) < 25) tone += energy;
            }
            mic.samples.push({phase: mic.phase, time: performance.now(),
                rms: Math.sqrt(wave.reduce((energy, value) => energy + value ** 2, 0) / wave.length),
                tone: total ? tone / total : 0, live: track.readyState === "live" && !track.muted});
        }, 100);
    } catch (error) {
        mic.status = error.name;
        mic.track?.stop();
    }
})();
