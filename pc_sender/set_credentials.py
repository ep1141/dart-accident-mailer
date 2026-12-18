"""Knox 포털 로그인 정보를 Windows 자격 증명 관리자에 저장한다(박에녹 님이 직접 터미널에서 한 번 실행).
비밀번호는 화면에 표시되지 않고 파일에도 남지 않는다. 사용: py -3 set_credentials.py
삭제하려면: py -3 set_credentials.py --delete
"""
import getpass
import sys

import keyring

SERVICE = "knox-portal-mailer"

if "--delete" in sys.argv:
    uid = input("삭제할 아이디: ").strip()
    keyring.delete_password(SERVICE, uid)
    keyring.delete_password(SERVICE, "__user__")
    print("삭제했습니다.")
else:
    uid = input("Knox 아이디: ").strip()
    pw = getpass.getpass("Knox 비밀번호(입력해도 보이지 않습니다): ")
    keyring.set_password(SERVICE, uid, pw)
    keyring.set_password(SERVICE, "__user__", uid)  # 어떤 아이디를 쓸지 기록
    print("자격 증명 관리자에 저장했습니다.")
