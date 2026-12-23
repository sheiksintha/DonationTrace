// DonationTrace UI and Client-side Interactivity

document.addEventListener('DOMContentLoaded', function () {
    // Quick Amount Selectors for Money Donation
    const amountButtons = document.querySelectorAll('.btn-preset-amount');
    const amountInput = document.querySelector('#id_amount');

    if (amountButtons.length > 0 && amountInput) {
        amountButtons.forEach(btn => {
            btn.addEventListener('click', function () {
                amountButtons.forEach(b => b.classList.remove('active', 'btn-primary'));
                amountButtons.forEach(b => b.classList.add('btn-outline-primary'));

                this.classList.remove('btn-outline-primary');
                this.classList.add('active', 'btn-primary');

                const val = this.getAttribute('data-amount');
                if (val !== 'custom') {
                    amountInput.value = val;
                } else {
                    amountInput.value = '';
                    amountInput.focus();
                }
            });
        });
    }

    // Auto-sync Camp selection, Item Name, and Unit with Requirement dropdown (CSP-safe via json_script)
    const reqSelect = document.querySelector('#id_requirement');
    const campSelect = document.querySelector('#id_relief_camp');
    const itemInput = document.querySelector('#id_item_name');
    const unitSelect = document.querySelector('#id_unit');
    const syncDataEl = document.getElementById('material-requirement-sync-data');

    if (reqSelect && campSelect && syncDataEl) {
        let requirementSyncMap = {};
        try {
            requirementSyncMap = JSON.parse(syncDataEl.textContent) || {};
        } catch (e) {
            requirementSyncMap = {};
        }

        const hasSelectOption = function (selectEl, value) {
            if (!selectEl || !value) return false;
            return Array.prototype.some.call(selectEl.options, function (opt) {
                return opt.value === String(value);
            });
        };

        const syncFromRequirement = function (syncDetails) {
            const reqId = reqSelect.value;
            const info = reqId ? requirementSyncMap[reqId] : null;
            if (!info) return;

            if (info.camp_id && hasSelectOption(campSelect, info.camp_id)) {
                campSelect.value = String(info.camp_id);
            }
            if (syncDetails) {
                if (itemInput && info.item_name) {
                    itemInput.value = info.item_name;
                }
                if (unitSelect && info.unit && hasSelectOption(unitSelect, info.unit)) {
                    unitSelect.value = info.unit;
                }
            }
        };

        reqSelect.addEventListener('change', function () {
            syncFromRequirement(true);
        });

        campSelect.addEventListener('change', function () {
            const selectedCampId = campSelect.value;
            const currentReqId = reqSelect.value;
            const info = currentReqId ? requirementSyncMap[currentReqId] : null;
            if (info && selectedCampId && String(info.camp_id) !== String(selectedCampId)) {
                reqSelect.value = '';
            }
        });

        if (reqSelect.value && !campSelect.value) {
            syncFromRequirement(false);
        }
    }

    // Auto-submit filter dropdowns without inline JS event attributes
    const autoSubmitFields = document.querySelectorAll('[data-auto-submit="true"]');
    autoSubmitFields.forEach(function (field) {
        field.addEventListener('change', function () {
            if (this.form) {
                this.form.submit();
            }
        });
    });

    // Auto close messages after 6s (guarded when Bootstrap JS bundle is unavailable)
    if (typeof bootstrap !== 'undefined' && typeof bootstrap.Alert === 'function') {
        const alerts = document.querySelectorAll('.alert-dismissible');
        alerts.forEach(function (alert) {
            setTimeout(function () {
                try {
                    const bsAlert = new bootstrap.Alert(alert);
                    bsAlert.close();
                } catch (e) {}
            }, 6000);
        });
    }
});
