document.addEventListener('DOMContentLoaded', function () {
    const fileInput = document.getElementById('id_payment_screenshot');
    const previewContainer = document.getElementById('screenshotPreviewContainer');
    const previewImg = document.getElementById('screenshotPreview');
    const sizeErrorEl = document.getElementById('screenshotSizeError');

    const clearScreenshotPreview = function () {
        if (previewImg) {
            previewImg.removeAttribute('src');
        }
        if (previewContainer) {
            previewContainer.classList.add('d-none');
        }
    };

    const setSizeError = function (msg) {
        if (!sizeErrorEl) return;
        if (msg) {
            sizeErrorEl.textContent = msg;
            sizeErrorEl.classList.remove('d-none');
        } else {
            sizeErrorEl.textContent = '';
            sizeErrorEl.classList.add('d-none');
        }
    };

    if (fileInput && previewContainer && previewImg) {
        previewImg.addEventListener('error', clearScreenshotPreview);

        fileInput.addEventListener('change', function (e) {
            const file = e.target.files && e.target.files[0];
            setSizeError('');
            if (!file) {
                clearScreenshotPreview();
                return;
            }
            if (file.size > 5 * 1024 * 1024) {
                fileInput.value = '';
                clearScreenshotPreview();
                setSizeError('File size exceeds 5 MB limit. Please upload a smaller screenshot.');
                return;
            }
            if (typeof FileReader !== 'function') {
                clearScreenshotPreview();
                return;
            }
            const reader = new FileReader();
            reader.onload = function (evt) {
                if (evt.target && evt.target.result) {
                    previewImg.src = evt.target.result;
                    previewContainer.classList.remove('d-none');
                }
            };
            reader.onerror = clearScreenshotPreview;
            reader.readAsDataURL(file);
        });
    }

    function copyTextFallback(text) {
        if (!document || typeof document.execCommand !== 'function' || !document.body) {
            return false;
        }
        const textarea = document.createElement('textarea');
        textarea.value = text;
        textarea.setAttribute('readonly', '');
        textarea.className = 'dt-clipboard-textarea';
        document.body.appendChild(textarea);

        let copied = false;
        try {
            textarea.focus({ preventScroll: true });
            textarea.select();
            if (typeof textarea.setSelectionRange === 'function') {
                textarea.setSelectionRange(0, text.length);
            }
            copied = Boolean(document.execCommand('copy'));
        } catch (err) {
            copied = false;
        } finally {
            document.body.removeChild(textarea);
        }
        return copied;
    }

    function copyTextToClipboard(text) {
        if (!text) {
            return Promise.resolve(false);
        }
        if (
            typeof navigator !== 'undefined' &&
            navigator.clipboard &&
            typeof navigator.clipboard.writeText === 'function' &&
            (typeof window === 'undefined' || window.isSecureContext !== false)
        ) {
            return navigator.clipboard.writeText(text).then(
                function () {
                    return true;
                },
                function () {
                    return copyTextFallback(text);
                }
            );
        }
        return Promise.resolve(copyTextFallback(text));
    }

    function setButtonIconAndLabel(button, iconClass, labelText) {
        while (button.firstChild) {
            button.removeChild(button.firstChild);
        }
        const icon = document.createElement('i');
        icon.className = iconClass;
        button.appendChild(icon);
        button.appendChild(document.createTextNode(' ' + labelText));
    }

    const copyUpiBtn = document.getElementById('copyUpiIdBtn');
    const copyUpiFeedback = document.getElementById('copyUpiFeedback');
    let resetTimerId = null;

    if (copyUpiBtn) {
        copyUpiBtn.addEventListener('click', function () {
            const upiId = (this.getAttribute('data-upi-id') || '').trim();
            copyTextToClipboard(upiId).then(function (succeeded) {
                if (resetTimerId !== null) {
                    clearTimeout(resetTimerId);
                }
                copyUpiBtn.classList.remove('btn-outline-secondary', 'btn-outline-success', 'btn-outline-danger');

                if (succeeded) {
                    copyUpiBtn.classList.add('btn-outline-success');
                    setButtonIconAndLabel(copyUpiBtn, 'bi bi-check2', 'Copied');
                    if (copyUpiFeedback) {
                        copyUpiFeedback.textContent = 'Copied UPI ID: ' + upiId;
                        copyUpiFeedback.className = 'small text-success fw-semibold mt-1';
                    }
                } else {
                    copyUpiBtn.classList.add('btn-outline-danger');
                    setButtonIconAndLabel(copyUpiBtn, 'bi bi-exclamation-circle', 'Copy failed');
                    if (copyUpiFeedback) {
                        copyUpiFeedback.textContent = 'Could not copy automatically. Please select and copy the UPI ID manually.';
                        copyUpiFeedback.className = 'small text-danger mt-1';
                    }
                }

                resetTimerId = setTimeout(function () {
                    copyUpiBtn.classList.remove('btn-outline-success', 'btn-outline-danger');
                    copyUpiBtn.classList.add('btn-outline-secondary');
                    setButtonIconAndLabel(copyUpiBtn, 'bi bi-clipboard', 'Copy');
                }, 2500);
            });
        });
    }
});
