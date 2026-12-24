INTERNAL_ERROR_MESSAGE = "系统出现故障，请联系开发人员"
CLASSIFICATION_AREA_ERROR_MESSAGE = "分类图已保存，面积统计失败。无需重新识别，请联系开发人员"

PUBLIC_INTERNAL_ERRORS = {
    "REGISTER_INTERNAL_ERROR": (
        "系统故障，暂时无法确认注册结果。请先用注册手机号和密码尝试登录，并联系开发人员核实"
    ),
    "PHONE_CHANGE_INTERNAL_ERROR": (
        "系统故障，暂时无法确认换号结果。请刷新页面，在“修改用户资料”核对手机号，并联系开发人员"
    ),
    "PASSWORD_RESET_VERIFICATION_INTERNAL_ERROR": "系统未能完成重置密码的手机验证，请联系开发人员",
    "PASSWORD_RESET_INTERNAL_ERROR": (
        "系统故障，暂时无法确认新密码是否已保存。请先用新密码尝试登录，并联系开发人员核实"
    ),
    "ACCOUNT_CLOSURE_INTERNAL_ERROR": "系统故障，暂时无法确认账号是否已注销。请联系开发人员核实，先不要重复注销",
    "CLASSIFICATION_AREA_INTERNAL_ERROR": CLASSIFICATION_AREA_ERROR_MESSAGE,
    "IDENTIFICATION_VECTOR_EXPORT_INTERNAL_ERROR": "系统暂时无法导出识别结果的矢量文件，请联系开发人员",
    "CHANGE_ZIP_INTERNAL_ERROR": "系统无法将变化结果打包为 ZIP，请联系开发人员",
}


class InferenceUnavailableError(RuntimeError):
    error_code = "INFERENCE_UNAVAILABLE"
    message = "系统暂时无法运行识别或检测模型，请联系开发人员"

    def __init__(self):
        super().__init__(self.message)
