/* The payment-terms rule on the screens — the same as partners.terms.compute_due_date:
   from the invoice date: date + days; from the month end (MONTH_END): the invoice month's last day + days.
   dateStr 'YYYY-MM-DD' (empty -> today) -> 'YYYY-MM-DD'. */
window.masarDueDate = function (dateStr, days, basis) {
    var d;
    if (dateStr) { var p = String(dateStr).split('-').map(Number); d = new Date(p[0], p[1] - 1, p[2]); }
    else { d = new Date(); d = new Date(d.getFullYear(), d.getMonth(), d.getDate()); }
    if (basis === 'MONTH_END') d = new Date(d.getFullYear(), d.getMonth() + 1, 0);
    d.setDate(d.getDate() + (parseInt(days, 10) || 0));
    var pad = function (n) { return (n < 10 ? '0' : '') + n; };
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
};
