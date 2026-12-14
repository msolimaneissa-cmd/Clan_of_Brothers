"""Synthetic, network-free example of an Epic promotion."""
def offer():
    return {'id': '123', 'namespace': 'synthetic', 'title': 'Example game',
            'description': 'A complete game.', 'status': 'ACTIVE', 'offerType': 'BASE_GAME',
            'price': {'totalPrice': {'originalPrice': 1999, 'discountPrice': 0}},
            'promotions': {'promotionalOffers': [{'promotionalOffers': [
                {'startDate': '2020-01-01T00:00:00Z', 'endDate': '2099-01-02T00:00:00Z',
                 'discountSetting': {'discountType': 'PERCENTAGE', 'discountPercentage': 0}}]}]},
            'offerMappings': [{'pageType': 'productHome', 'pageSlug': 'example-game'}],
            'keyImages': [{'type': 'OfferImageWide', 'url': 'https://cdn1.epicgames.com/example.jpg'}]}


def payload(*items):
    return {'data': {'Catalog': {'searchStore': {'elements': list(items)}}}}
