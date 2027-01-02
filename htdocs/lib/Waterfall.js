//
// Waterfall colors
//

function Waterfall() {}

Waterfall.colors       = chroma.scale([0x000000, 0xFFFFFF]).colors(256, 'rgb');
Waterfall.levels       = { min: -150, max: 0 };
Waterfall.fixed_levels = { min: -150, max: 0 };
Waterfall.auto_levels  = { min: -150, max: 0 };
Waterfall.cont_levels  = { min: -150, max: 0 };
Waterfall.auto_min_range = 0;
Waterfall.measure_minmax_now = false;
Waterfall.measure_minmax_continuous = false;
Waterfall.windowSpectrumEnabled = false;
Waterfall.windowSpectrumSourceReady = false;
Waterfall.windowSpectrumSequence = -1;
Waterfall.windowSpectrumAccepted = -1;
Waterfall.windowSpectrumMinimum = 0;
Waterfall.windowSpectrumSent = null;
Waterfall.windowSpectrumTimer = null;
Waterfall.windowSpectrumLastSend = -Infinity;
Waterfall.frame = null;

// Get current waterfall min/max levels range.
Waterfall.getRange = function() {
    return this.levels;
};

// Set waterfall color theme, passed as an array of
// integer RGB values.
Waterfall.setTheme = function(theme) {
    this.colors = chroma.scale(theme).colors(256, 'rgb');
};

// Configure waterfall parameters from the attributes
// sent by the server.
Waterfall.configure = function(config) {
    if ('waterfall_levels' in config)
        this.fixed_levels = config['waterfall_levels'];
    if ('waterfall_auto_levels' in config)
        this.auto_levels = config['waterfall_auto_levels'];
    if ('waterfall_auto_min_range' in config)
        this.auto_min_range = config['waterfall_auto_min_range'];
    if ('waterfall_auto_level_default_mode' in config)
        this.toggleContinuousRange(config['waterfall_auto_level_default_mode']);
};

// Use one-time automatic min/max level update.
Waterfall.setAutoRange = function() {
    this.measure_minmax_now = true;
};

// Use default min/max levels.
Waterfall.setDefaultRange = function() {
    this.levels.min = this.fixed_levels.min;
    this.levels.max = this.fixed_levels.max;
    this.updateSliders();
    this.resetContinuousColors();
};

// Enable continuous min/max level updates.
Waterfall.toggleContinuousRange = function(on) {
    // If no argument given, toggle continuous mode
    on = typeof(on) === 'undefined'? !this.measure_minmax_continuous : on;

    this.measure_minmax_continuous = on;

    var autoButton = $('#openwebrx-waterfall-colors-auto');
    autoButton[on ? 'addClass' : 'removeClass']('highlighted');
    $('#openwebrx-waterfall-color-min, #openwebrx-waterfall-color-max').prop('disabled', on);
};

// Update waterfall min/max levels from sliders.
Waterfall.updateColors = function(which) {
    var $wfmax = $("#openwebrx-waterfall-color-max");
    var $wfmin = $("#openwebrx-waterfall-color-min");

    this.levels.max = parseInt($wfmax.val());
    this.levels.min = parseInt($wfmin.val());

    if (this.levels.min >= this.levels.max) {
        if (!which) {
            this.levels.min = this.levels.max -1;
        } else {
            this.levels.max = this.levels.min + 1;
        }
    }

    this.updateSliders();
};

// Update waterfall level sliders from min/max levels.
Waterfall.updateSliders = function() {
    $('#openwebrx-waterfall-color-max')
        .val(this.levels.max)
        .attr('title', 'Waterfall maximum level (' + Math.round(this.levels.max) + ' dB)');
    $('#openwebrx-waterfall-color-min')
        .val(this.levels.min)
        .attr('title', 'Waterfall minimum level (' + Math.round(this.levels.min) + ' dB)');
};

// Update automatic min/max levels.
Waterfall.updateAutoColors = function(levels) {
    var min_level = levels.min - this.auto_levels.min;
    var max_level = levels.max + this.auto_levels.max;

    max_level = Math.max(min_level + (this.auto_min_range || 0), max_level);

    this.levels.min = min_level;
    this.levels.max = max_level;
    this.updateSliders();
};

// Reset continuous min/max levels.
Waterfall.resetContinuousColors = function() {
    this.cont_levels.min = this.levels.min;
    this.cont_levels.max = this.levels.max;
};

// Update continous min/max levels.
Waterfall.updateContinuousColors = function(levels) {
    if (levels.max > this.cont_levels.max + 1) {
        this.cont_levels.max += 1;
    } else if (levels.max < this.cont_levels.max - 1) {
        this.cont_levels.max -= 0.1;
    }

    if (levels.min < this.cont_levels.min - 1) {
        this.cont_levels.min -= 1;
    } else if (levels.min > this.cont_levels.min + 1) {
        this.cont_levels.min += 0.1;
    }

    this.updateAutoColors(this.cont_levels);
};

// Measure min/max levels from the incoming data, if necessary.
Waterfall.measureRange = function(data, frameStart, frameEnd) {
    // Drop out unless we actually need to measure levels
    if (!this.measure_minmax_now && !this.measure_minmax_continuous) return;

    // Get visible range of frequencies
    var range = get_visible_freq_range();
    if (!range || !bandwidth) return;
    var sdrStart = center_freq - bandwidth / 2;
    if (typeof(frameStart) !== 'number' || typeof(frameEnd) !== 'number' || frameEnd <= frameStart) {
        frameStart = sdrStart;
        frameEnd = sdrStart + bandwidth;
    }
    var frameSpan = frameEnd - frameStart;

    // This is based on an oversampling factor of about 1.25
    var visStart = Math.max(0.1, (range.start - sdrStart) / bandwidth);
    var visEnd   = Math.min(0.9, (range.end - sdrStart) / bandwidth);

    // Align to the range edges, do not let things flip over
    if (visStart >= 0.9)
        visStart = visEnd - range.bw / bandwidth;
    else if (visEnd <= 0.1)
        visEnd = visStart + range.bw / bandwidth;

    var freqStart = Math.max(frameStart, sdrStart + visStart * bandwidth);
    var freqEnd   = Math.min(frameEnd, sdrStart + visEnd * bandwidth);
    if (freqEnd <= freqStart) {
        freqStart = Math.max(frameStart, range.start);
        freqEnd   = Math.min(frameEnd, range.end);
    }

    // Find min/max levels within the range
    var sliceStart = Math.max(0, Math.min(data.length, Math.floor((freqStart - frameStart) / frameSpan * data.length)));
    var sliceEnd   = Math.max(0, Math.min(data.length, Math.ceil((freqEnd - frameStart) / frameSpan * data.length)));
    data = sliceEnd > sliceStart ? data.slice(sliceStart, sliceEnd) : data;
    if (!data.length) return;
    var levels = {
        min: Math.min.apply(Math, data),
        max: Math.max.apply(Math, data)
    };

    if (this.measure_minmax_now) {
        this.measure_minmax_now = false;
        this.updateAutoColors(levels);
        this.resetContinuousColors();
    }

    if (this.measure_minmax_continuous) {
        this.updateContinuousColors(levels);
    }
};

// Reset per-user window spectrum state and clear waterfall/spectrum buffers.
Waterfall.resetWindowSpectrum = function(resetSession = false) {
    clearTimeout(this.windowSpectrumTimer);
    this.windowSpectrumTimer = null;
    this.windowSpectrumSent = null;
    if (resetSession) {
        this.windowSpectrumEnabled = false;
        this.windowSpectrumSourceReady = false;
        this.windowSpectrumSequence = -1;
        this.windowSpectrumAccepted = -1;
        this.windowSpectrumMinimum = 0;
        this.windowSpectrumLastSend = -Infinity;
    } else {
        this.windowSpectrumMinimum = this.windowSpectrumSequence + 1;
    }
    this.frame = null;
    waterfall_clear();
    if (spectrum) spectrum.resetData();
};

// Enable or disable per-user window spectrum calculation.
Waterfall.setWindowSpectrumEnabled = function(enabled) {
    this.windowSpectrumEnabled = !!enabled;
};

// Update SDR source readiness for window spectrum calculation.
Waterfall.setWindowSpectrumSourceReady = function(ready) {
    this.windowSpectrumSourceReady = !!ready;
    this.resetWindowSpectrum();
    this.scheduleWindowSpectrum();
};

// Request a window spectrum update for the currently visible frequency range.
Waterfall.scheduleWindowSpectrum = function() {
    if (!this.windowSpectrumEnabled || !this.windowSpectrumSourceReady || !Number.isFinite(center_freq) ||
        !bandwidth || !waterfallWidth() ||
        !ws || ws.readyState !== WebSocket.OPEN || this.windowSpectrumTimer !== null) return;

    var visible = get_visible_freq_range();
    var low = center_freq - bandwidth / 2;
    var high = center_freq + bandwidth / 2;
    var width = zoom_level === 0 ? bandwidth : Math.min(bandwidth, visible.bw * 1.2);
    var start = Math.max(low, Math.min(high - width, visible.start - (width - visible.bw) / 2));
    var end = width === bandwidth ? high : Math.min(high, start + width);
    if (this.windowSpectrumSent && this.windowSpectrumSent.start === start && this.windowSpectrumSent.end === end) return;

    var delay = 100 - (performance.now() - this.windowSpectrumLastSend);
    if (delay > 0) {
        var me = this;
        this.windowSpectrumTimer = setTimeout(function() {
            me.windowSpectrumTimer = null;
            me.scheduleWindowSpectrum();
        }, Math.ceil(delay));
        return;
    }

    this.windowSpectrumLastSend = performance.now();
    this.windowSpectrumSent = { start: start, end: end };
    ws.send(JSON.stringify({
        type: "spectrumcontrol",
        params: {
            sequence: ++this.windowSpectrumSequence,
            window_start: start,
            window_end: end
        }
    }));
};

// Decode and render a primary FFT frame covering [start, end].
Waterfall.renderSpectrum = function(data, start, end) {
    var values;
    if (fft_compression === "none") {
        if (data.byteLength !== fft_size * 4) return false;
        values = new Float32Array(data);
    } else if (fft_compression === "adpcm") {
        fft_codec.reset();
        var decoded = fft_codec.decode(new Uint8Array(data));
        if (decoded.length - COMPRESS_FFT_PAD_N !== fft_size) return false;
        values = new Float32Array(fft_size);
        for (var i = 0; i < values.length; i++) values[i] = decoded[i + COMPRESS_FFT_PAD_N] / 100;
    } else {
        return false;
    }

    if (!this.frame || this.frame.start !== start || this.frame.end !== end ||
        this.frame.bins !== values.length) {
        finish_waterfall_canvas();
        if (spectrum) spectrum.resetData();
        this.frame = { start: start, end: end, bins: values.length };
    }
    waterfall_add(values, start, end);
    if (spectrum) spectrum.update(values, start, end);
    if (scanner) scanner.update(values, start, end);
    monitorLevels(values, start, end);
    return true;
};

// Process a shared full-span FFT frame (binary message type 1).
Waterfall.updateSharedSpectrum = function(data) {
    if (bandwidth && (!this.windowSpectrumEnabled || this.windowSpectrumAccepted < 0)) {
        this.renderSpectrum(data, center_freq - bandwidth / 2, center_freq + bandwidth / 2);
    }
};

// Process a per-user windowed FFT frame (binary message type 5).
Waterfall.updateWindowSpectrum = function(data) {
    if (!this.windowSpectrumEnabled || data.byteLength < 20) return;
    var header = new DataView(data);
    var sequence = header.getUint32(0, true);
    if (sequence < Math.max(this.windowSpectrumMinimum, this.windowSpectrumAccepted)) return;
    var start = header.getFloat64(4, true);
    var end = header.getFloat64(12, true);
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start) return;
    if (!this.renderSpectrum(data.slice(20), start, end)) return;
    if (sequence === this.windowSpectrumSequence && sequence > this.windowSpectrumAccepted && this.windowSpectrumSent) {
        performance.clearMeasures("waterfall-window-first-frame");
        performance.measure("waterfall-window-first-frame", { start: this.windowSpectrumLastSend });
    }
    this.windowSpectrumAccepted = sequence;
};

// Create a color based on the dB value and current color theme.
Waterfall.makeColor = function(db) {
    var v = (db - this.levels.min) / (this.levels.max - this.levels.min);
    v = Math.max(0, Math.min(1, v)) * (this.colors.length - 1);
    var i = Math.floor(v);
    v = v - i;

    if (v == 0) {
        return this.colors[i];
    } else {
        var c0 = this.colors[i];
        var c1 = this.colors[i+1];
        return [
            c0[0] + v * (c1[0] - c0[0]),
            c0[1] + v * (c1[1] - c0[1]),
            c0[2] + v * (c1[2] - c0[2])
        ];
    }
};

// Draw a single line of waterfall pixels based on the input data.
Waterfall.drawLine = function(out, data, offset = 0) {
    var y = 0;
    for (var x = 0; x < data.length; x++) {
        var color = this.makeColor(data[x] + offset);
        out[y++] = color[0];
        out[y++] = color[1];
        out[y++] = color[2];
        out[y++] = 255;
    }
};
