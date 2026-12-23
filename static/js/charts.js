document.addEventListener('DOMContentLoaded', function () {
    if (typeof Chart === 'undefined') {
        return;
    }

    const parseChartJson = function (elementId, fallback) {
        const el = document.getElementById(elementId);
        if (!el) return fallback;
        try {
            return JSON.parse(el.textContent);
        } catch (e) {
            return fallback;
        }
    };

    const statusLabels = ['Created', 'Verified', 'Allocated', 'Dispatched', 'Received', 'Delivered'];
    const statusColors = ['#6c757d', '#17a2b8', '#ffc107', '#fd7e14', '#20c997', '#28a745'];

    // Donor dashboard charts
    const donorTypeCtx = document.getElementById('donorTypeChart');
    if (donorTypeCtx) {
        new Chart(donorTypeCtx, {
            type: 'doughnut',
            data: {
                labels: ['Money (UPI)', 'Relief Materials'],
                datasets: [{
                    data: parseChartJson('donor-chart-type-data', [0, 0]),
                    backgroundColor: ['#28a745', '#0d6efd'],
                    borderWidth: 2,
                    hoverOffset: 4
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: {
                        position: 'bottom',
                        labels: { boxWidth: 12, padding: 15 }
                    }
                },
                cutout: '65%'
            }
        });
    }

    const donorStatusCtx = document.getElementById('donorStatusChart');
    if (donorStatusCtx) {
        new Chart(donorStatusCtx, {
            type: 'bar',
            data: {
                labels: statusLabels,
                datasets: [{
                    label: 'Donations in Stage',
                    data: parseChartJson('donor-chart-status-data', [0, 0, 0, 0, 0, 0]),
                    backgroundColor: statusColors,
                    borderRadius: 6
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    y: {
                        beginAtZero: true,
                        ticks: { stepSize: 1 }
                    }
                },
                plugins: {
                    legend: { display: false }
                }
            }
        });
    }

    // India impact analytics charts
    const indiaTypeCtx = document.getElementById('donationTypeChart');
    if (indiaTypeCtx) {
        new Chart(indiaTypeCtx, {
            type: 'doughnut',
            data: {
                labels: ['Money (UPI)', 'Relief Materials'],
                datasets: [{
                    data: parseChartJson('india-chart-type-data', [0, 0]),
                    backgroundColor: ['#28a745', '#0d6efd'],
                    hoverOffset: 6
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                plugins: {
                    legend: {
                        position: 'bottom',
                        labels: { boxWidth: 14, padding: 15 }
                    }
                },
                cutout: '60%'
            }
        });
    }

    const indiaStatusCtx = document.getElementById('donationStatusChart');
    if (indiaStatusCtx) {
        new Chart(indiaStatusCtx, {
            type: 'bar',
            data: {
                labels: statusLabels,
                datasets: [{
                    label: 'Active Donations in Stage',
                    data: parseChartJson('india-chart-status-data', [0, 0, 0, 0, 0, 0]),
                    backgroundColor: statusColors,
                    borderRadius: 6
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    y: {
                        beginAtZero: true,
                        ticks: { stepSize: 1 }
                    }
                },
                plugins: {
                    legend: { display: false }
                }
            }
        });
    }

    const stateCountCtx = document.getElementById('stateCountChart');
    if (stateCountCtx) {
        new Chart(stateCountCtx, {
            type: 'bar',
            data: {
                labels: parseChartJson('india-state-labels-data', []),
                datasets: [{
                    label: 'Total Donations',
                    data: parseChartJson('india-state-totals-data', []),
                    backgroundColor: '#0d6efd',
                    borderRadius: 6
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                indexAxis: 'y',
                scales: {
                    x: {
                        beginAtZero: true,
                        ticks: { stepSize: 1 }
                    }
                },
                plugins: {
                    legend: { display: false }
                }
            }
        });
    }

    const stateMoneyCtx = document.getElementById('stateMoneyChart');
    if (stateMoneyCtx) {
        new Chart(stateMoneyCtx, {
            type: 'bar',
            data: {
                labels: parseChartJson('india-money-state-labels-data', []),
                datasets: [{
                    label: 'Total Money (₹)',
                    data: parseChartJson('india-money-state-totals-data', []),
                    backgroundColor: '#198754',
                    borderRadius: 6
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    y: {
                        beginAtZero: true,
                        ticks: {
                            callback: function (val) { return '₹' + Number(val || 0).toLocaleString('en-IN'); }
                        }
                    }
                },
                plugins: {
                    legend: { display: false }
                }
            }
        });
    }

    const matCtx = document.getElementById('materialCategoriesChart');
    if (matCtx) {
        new Chart(matCtx, {
            type: 'bar',
            data: {
                labels: parseChartJson('india-item-labels-data', []),
                datasets: [{
                    label: 'Number of Material Shipments',
                    data: parseChartJson('india-item-counts-data', []),
                    backgroundColor: '#6f42c1',
                    borderRadius: 6
                }]
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                scales: {
                    y: {
                        beginAtZero: true,
                        ticks: { stepSize: 1 }
                    }
                },
                plugins: {
                    legend: { display: false }
                }
            }
        });
    }
});
