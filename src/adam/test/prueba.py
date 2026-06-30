#function_list = []
import logging

def lof_result(logger):
    def decorate(func_or_class):
        #function_list.append(func_or_class)
        def wrapper(*args, **kwargs):
            res = func_or_class(*args, **kwargs)
            logger(res)
            return res
        return wrapper
    return decorate

#print(function_list)

@lof_result(logging.error)
@lof_result(print)
def complicated_function(integer):
    return f"Complicated value: {integer}"


#print(function_list)
#print(complicated_function())

complicated_function(2)