/**
 * Settings → Meshpoint: device-wide display unit preferences.
 */

class MeshpointDisplayForm {
    constructor(rootEl, displayState) {
        this.root = rootEl;
        this._statusEl = rootEl.querySelector('[data-display-units-status]');
        this._tempInputs = Array.from(rootEl.querySelectorAll('[data-display-temp]'));
        this._distInputs = Array.from(rootEl.querySelectorAll('[data-display-distance]'));
        this._saveButton = rootEl.querySelector('[data-display-save]');
        if (!this._saveButton) return;
        this._saveButton.addEventListener('click', () => this._save());
        for (const input of [...this._tempInputs, ...this._distInputs]) {
            input.addEventListener('change', () => this._setStatus('', 'Unsaved changes.'));
        }
        this._syncInputs();
        if (displayState === 'unset') {
            this._setStatus('', 'Using local preferences until you save units for this Meshpoint.');
        } else if (displayState === 'error') {
            this._setStatus('error', 'Could not load shared units. Reload before saving.');
            for (const el of [this._saveButton, ...this._tempInputs, ...this._distInputs]) el.disabled = true;
        }
    }

    _syncInputs() {
        const prefs = window.MeshpointDisplayUnits.getPrefs();
        this._tempInputs.forEach((el) => {
            el.checked = el.value === prefs.temperature;
        });
        this._distInputs.forEach((el) => {
            el.checked = el.value === prefs.distance;
        });
    }

    async _save() {
        if (this._saveButton.disabled) return;
        const temperature = this._tempInputs.find(el => el.checked).value;
        const distance = this._distInputs.find(el => el.checked).value;
        const controls = [this._saveButton, ...this._tempInputs, ...this._distInputs];
        controls.forEach(el => { el.disabled = true; });
        this._setStatus('', 'Saving...');
        try {
            await window.MeshpointDisplayUnits.saveDevicePrefs({ temperature, distance });
            this._setStatus('success', 'Saved on this Meshpoint.');
        } catch {
            this._syncInputs();
            this._setStatus('error', 'Could not confirm the save. Reload to check the device settings.');
        } finally {
            controls.forEach(el => { el.disabled = false; });
        }
    }

    _setStatus(kind, message) {
        if (!this._statusEl) return;
        this._statusEl.dataset.kind = kind;
        this._statusEl.textContent = message;
    }
}

window.MeshpointDisplayForm = MeshpointDisplayForm;
