(() => {
    const form = document.querySelector('[data-document-upload]');
    if (!form) return;
    const input = form.querySelector('input[type="file"]');
    const summary = form.querySelector('[data-upload-summary]');
    const status = form.querySelector('[data-upload-status]');
    const button = form.querySelector('button[type="submit"]');
    let submitting = false;
    input.addEventListener('change', () => {
        const files = Array.from(input.files || []);
        const total = files.reduce((sum, file) => sum + file.size, 0);
        let error = '';
        if (files.length > 10) error = 'Select up to 10 documents at a time.';
        else if (total > 75 * 1024 * 1024) error = 'Keep the total upload at 75 MB or smaller.';
        else if (files.some(file => file.size > Number(input.dataset.maxFileBytes))) {
            error = 'One or more files exceed the per-file size limit shown above.';
        }
        input.setCustomValidity(error);
        summary.replaceChildren();
        if (!files.length) return;
        const heading = document.createElement('p');
        heading.textContent = files.length + ' document(s) selected · ' + (total / (1024 * 1024)).toFixed(1) + ' MB';
        summary.append(heading);
        const list = document.createElement('ul');
        files.slice(0, 10).forEach(file => {
            const item = document.createElement('li');
            item.textContent = file.name;
            list.append(item);
        });
        summary.append(list);
        if (error) {
            const notice = document.createElement('p');
            notice.className = 'text-danger';
            notice.textContent = error;
            summary.append(notice);
        }
    });
    form.addEventListener('submit', event => {
        if (submitting) { event.preventDefault(); return; }
        if (event.defaultPrevented || !form.checkValidity()) return;
        submitting = true;
        button.disabled = true;
        button.textContent = 'Uploading…';
        status.textContent = 'Uploading your documents. Please keep this page open.';
    });
    window.addEventListener('pageshow', () => {
        submitting = false;
        button.disabled = false;
        button.textContent = 'Upload documents';
        status.textContent = '';
    });
})();
