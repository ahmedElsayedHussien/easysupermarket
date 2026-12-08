"""The registered sources (datasets) and ready-made reports (presets)."""
DATASETS = {}
PRESETS = {}


def register_dataset(dataset):
    DATASETS[dataset.key] = dataset
    return dataset


def register_preset(preset):
    sel = preset.selection
    if sel.dataset not in DATASETS:
        raise KeyError(f'unknown dataset {sel.dataset!r} for report {preset.key!r}')
    ds = DATASETS[sel.dataset]
    unknown = [k for k in [*sel.dims, *sel.drill, *sel.filters] if k not in ds.dimensions]
    unknown += [f'{d}.{a}' for d, keys in sel.attrs.items() for a in keys
                if d not in sel.dims or a not in ds.dimensions[d].attributes]
    unknown += [f'option {k}' for k in sel.options if k not in ds.options]
    unknown += [k for k in sel.measures + ([sel.sort] if sel.sort else []) if k not in ds.measures
                and k not in ds.ratios]
    if unknown:
        raise KeyError(f'report {preset.key!r}: unknown keys {unknown}')
    PRESETS[preset.key] = preset
    return preset


def dataset_of(selection):
    return DATASETS[selection.dataset]
