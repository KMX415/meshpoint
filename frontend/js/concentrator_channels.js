// Adapted from valolen's read-only AXON concentrator view (8dc07eb).
class ConcentratorChannels {
    mount(root) {
        this.root = root;
        root.innerHTML = `
            <details class="r-card r-diagnostics">
                <summary><span class="r-card__title">Concentrator diagnostics</span>
                    <span class="r-card__subtitle" data-summary></span>
                </summary>
                <div class="r-diag-tools">
                    <span role="status" data-status></span>
                    <button type="button" class="r-btn r-btn--secondary">Refresh</button>
                </div>
                <div data-report></div>
            </details>`;
        this.summary = root.querySelector('[data-summary]');
        this.status = root.querySelector('[data-status]');
        this.report = root.querySelector('[data-report]');
        root.querySelector('button').addEventListener('click', () => this.refresh());
    }

    render(config) {
        this.request?.abort();
        this.root.hidden = !!window.PlatformContext?.isNodePlatform(config);
        if (!this.root.hidden) return this.refresh();
    }

    async refresh() {
        this.request?.abort();
        const current = this.request = new AbortController();
        this.status.textContent = 'Refreshing…';
        try {
            const response = await fetch('/api/concentrator/channels', {
                cache: 'no-store', credentials: 'same-origin', signal: current.signal,
            });
            if (!response.ok) throw Error('Unavailable');
            const data = await response.json();
            if (current.signal.aborted) return;
            this.root.hidden = data.available === false;
            if (!data.started) {
                this.report.replaceChildren();
                this.summary.textContent = 'Stopped';
                this.status.textContent = 'No running concentrator. Refresh after startup.';
                return;
            }
            const count = data.channels.filter(c => c.enabled).length;
            this.summary.textContent = count + ' of 9 receivers active';
            this.status.textContent = this.planStatus(data);
            this.draw(data);
        } catch {
            if (current.signal.aborted) return;
            this.summary.textContent = 'Unavailable';
            this.status.textContent = 'Unable to load diagnostics. Try refreshing.';
            this.report.replaceChildren();
        }
    }

    planStatus(data) {
        const notes = [];
        if (data.fallback) notes.push('Additional listeners unavailable. Running the main channel only.');
        if (data.plan_state === 'invalid') notes.push('Saved receive plan is invalid.');
        else if (data.plan_state === 'pending') notes.push('Saved receive plan differs from the running plan.');
        else if (data.plan_state === 'current') notes.push('Running plan matches the saved receive plan.');
        if (data.syncword == null) notes.push('Sync word unconfirmed.');
        return notes.join(' ');
    }

    draw(data) {
        const expanded = this.report.querySelector('.r-diag-tech')?.open;
        const mhz = hz => (hz / 1e6).toFixed(6).replace(/0{1,2}$/, '');
        const hex = n => n == null ? 'Unknown' : '0x' + n.toString(16).toUpperCase().padStart(2, '0');
        const profiles = {LONG_SLOW: 'LongSlow', LONG_MODERATE: 'LongModerate', CUSTOM_125: 'Custom 125'};
        this.report.innerHTML = `
            <div class="r-diag-scroll" tabindex="0" role="region" aria-label="Receiver details">
                <table><thead><tr><th>IF</th><th>Listener</th><th>MHz</th><th>Bandwidth</th>
                <th>SF</th><th>RF</th><th>Offset</th><th>Packets</th><th>Last RX</th></tr></thead>
                <tbody></tbody></table>
            </div>
            <details class="r-diag-tech"><summary>Radio details</summary><dl></dl></details>
            <p>Driver configuration accepted at startup. No live register reads. Counts show matched packets since service startup.</p>`;
        if (expanded) this.report.querySelector('.r-diag-tech').open = true;
        const rows = this.report.querySelector('tbody');
        const headings = this.report.querySelectorAll('th');
        const ordered = [...data.channels].sort((a,b) => (b.if_chain === 8) - (a.if_chain === 8));
        for (const ch of ordered) {
            const row = rows.insertRow();
            row.insertCell().textContent = 'IF' + ch.if_chain;
            if (!ch.enabled) {
                const cell = row.insertCell();
                cell.colSpan = 8;
                cell.textContent = 'Disabled';
                row.className = 'r-diag-disabled';
                continue;
            }
            const main = ch.if_chain === 8;
            const name = main ? 'Main channel' : ch.label || profiles[ch.preset] || 'Receive only';
            const last = ch.last_received ? new Date(ch.last_received).toLocaleString() : 'Never';
            for (const value of [name, mhz(ch.frequency_hz), ch.bandwidth_khz + ' kHz',
                main ? 'SF' + ch.spreading_factor : 'Multi', 'RF' + ch.rf_chain,
                (ch.if_offset_hz > 0 ? '+' : '') + ch.if_offset_hz / 1000 + ' kHz',
                ch.packets?.toLocaleString() ?? 'N/A', last]) {
                const cell = row.insertCell();
                cell.textContent = value;
                cell.dataset.heading = headings[cell.cellIndex].textContent;
            }
        }
        const list = this.report.querySelector('dl');
        for (const [label, value] of [
            ['RF0 center', mhz(data.rf_centers_hz[0]) + ' MHz'],
            ['RF1 center', mhz(data.rf_centers_hz[1]) + ' MHz'],
            ['Sync word', hex(data.syncword)],
            ['Main preamble', data.service_preamble],
            ['Multi-SF preamble', data.multisf_preamble],
        ]) {
            const dt = document.createElement('dt');
            const dd = document.createElement('dd');
            dt.textContent = label;
            dd.textContent = value == null ? 'Inactive' : typeof value === 'number' ? value + ' symbols' : value;
            list.append(dt, dd);
        }
    }
}
