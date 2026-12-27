"""Request-local placement for the two-Fabric native wiring download."""
from ipaddress import IPv4Network

from django import forms


def _name(label, max_length=62):
    return forms.RegexField(
        label=label, max_length=max_length, regex=r'^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?\Z',
        error_messages={'invalid': 'Use lowercase letters, digits and internal hyphens.'},
    )


def _asn(label):
    return forms.IntegerField(label=label, min_value=1, max_value=4294967295)


class FabricPlacementForm(forms.Form):
    scope = forms.CharField(widget=forms.HiddenInput)
    fabric = _name('Fabric name')
    domain = _name('Clos domain')
    leaf_start = _asn('First leaf ASN')
    leaf_end = _asn('Last leaf ASN')
    spine = _asn('Spine ASN')
    gateway = _asn('Gateway ASN')
    ipv4 = _name('IPv4 namespace', max_length=11)
    subnet = forms.CharField(label='IPv4 subnet (CIDR)', max_length=18)

    def clean_subnet(self):
        value = self.cleaned_data['subnet']
        try:
            network = IPv4Network(value)
        except ValueError:
            network = None
        if network is None or str(network) != value:
            raise forms.ValidationError('Enter an IPv4 network with its prefix, for example 10.61.0.0/16.')
        return network


class NativeExportForm(forms.Form):
    generation = forms.IntegerField(widget=forms.HiddenInput)
    vlan = _name('Shared VLAN namespace')
    start = forms.IntegerField(label='First VLAN', min_value=1, max_value=4094)
    end = forms.IntegerField(label='Last VLAN', min_value=1, max_value=4094)

    def __init__(self, data, *, scopes, generation):
        super().__init__(data, initial={'generation': generation})
        self.placements = [
            FabricPlacementForm(data, prefix=prefix, initial={'scope': scope})
            for prefix, scope in zip(('a', 'b'), scopes, strict=True)
        ]

    def clean(self):
        data = super().clean()
        # Validate both columns even when the first has errors.
        valid = [form.is_valid() for form in self.placements]
        names = {form.add_prefix(field) for form in (self, *self.placements) for field in form.fields}
        if any(key not in names or len(self.data.getlist(key)) != 1
               for key in self.data if key != 'csrfmiddlewaretoken'):
            raise forms.ValidationError('Unexpected or duplicate placement fields. Reopen the form.')
        if data.get('generation') != self.initial['generation']:
            raise forms.ValidationError('Generation changed. Reopen the form to check the new inventory.')
        if any(form.cleaned_data.get('scope') != form.initial['scope'] for form in self.placements):
            raise forms.ValidationError('Design scope changed. Reopen the form.')
        if not all(valid):
            raise forms.ValidationError('Check the highlighted Fabric settings.')
        if 'start' in data and 'end' in data and data['start'] > data['end']:
            self.add_error('end', 'The last VLAN must be at least the first VLAN.')
        a, b = (form.cleaned_data for form in self.placements)
        if a['fabric'] == b['fabric']:
            raise forms.ValidationError('Choose two distinct Fabric names.')
        if a['ipv4'] == b['ipv4']:
            raise forms.ValidationError('Each Fabric needs a separate IPv4 namespace.')
        if a['subnet'].overlaps(b['subnet']):
            raise forms.ValidationError('The IPv4 networks overlap.')
        ranges = []
        for target in (a, b):
            ranges.extend([(target['leaf_start'], target['leaf_end']),
                           (target['spine'], target['spine']), (target['gateway'], target['gateway'])])
        ranges.sort()
        if any(lo > hi for lo, hi in ranges) or any(x[1] >= y[0] for x, y in zip(ranges, ranges[1:])):
            raise forms.ValidationError('Check ASN ranges. All leaf, gateway and spine ASNs must be disjoint.')
        data['placement'] = {t['scope']: t for t in (a, b)}
        return data
