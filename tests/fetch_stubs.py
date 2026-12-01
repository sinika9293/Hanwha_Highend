"""테스트 전용 URL 상태 확인기 대역.

`content_quality.check_url/filter_items`는 기본(비활성) 확인기이거나 `StatusProvider`만 받는다. 테스트는 함수 하나를 감싼
`StubStatus`로 가짜 응답을 주입한다. 이 래퍼는 운영 코드에 없다(운영 코드에서 `StatusProvider`를 상속하는 것은 `safe_fetch`뿐이다).
"""

import content_quality as cq


class StubStatus(cq.StatusProvider):
    def __init__(self, fn):
        self._fn = fn
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        return self._fn(url)
